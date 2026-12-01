"""AdminHelperBot main loop."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Dict, Optional, Set

import mwparserfromhell

from . import messages
from .api import APIError, MediaWikiAPI
from .config import Config
from .logic import ARCHIVE, DONE, STALE, WAIT, evaluate
from .parser import NoticeboardParser, Section
from .status import AccountStatus, StatusChecker
from .timeutil import signature_re

log = logging.getLogger(__name__)


@dataclass
class PageRevision:
    text: str
    revid: int
    timestamp: str
    start_timestamp: str


def insert_reply(text: str, section: Section, reply: str) -> str:
    """Append *reply* at the end of *section*, keeping surrounding spacing."""
    chunk = text[section.start:section.end]
    stripped = chunk.rstrip()
    trailing = chunk[len(stripped):]
    if not trailing and section.end < len(text):
        trailing = "\n"
    new_chunk = stripped + "\n" + reply + (trailing if trailing else "\n")
    return text[:section.start] + new_chunk + text[section.end:]


class AdminHelperBot:
    def __init__(self, cfg: Config, api: Optional[MediaWikiAPI] = None,
                 meta_api: Optional[MediaWikiAPI] = None):
        self.cfg = cfg
        self.api = api or MediaWikiAPI(cfg.api_url, cfg.user_agent, cfg.maxlag)
        self.meta = meta_api or MediaWikiAPI(cfg.meta_api_url, cfg.user_agent, cfg.maxlag)
        self.checker = StatusChecker(self.api, self.meta)
        self.texts = cfg.texts
        self.page_title = self.texts.get("wiki.page_title")
        self.parser = NoticeboardParser(self.texts, cfg.temp_account_regex)
        self.state = self._load_state()
        self._dry_handled: Set[str] = set()
        self._missing_cache: Dict[str, bool] = {}
    # ------------------------------------------------------------------ setup
    def setup(self) -> None:
        if self.cfg.username and self.cfg.password:
            self.api.login(self.cfg.username, self.cfg.password)
        elif not self.cfg.dry_run:
            raise SystemExit("ADMINHELPERBOT_USERNAME / ADMINHELPERBOT_PASSWORD "
                             "are required unless --dry-run is used.")
        self._calibrate()

    def _calibrate(self) -> None:
        """Learn template redirects and what {{subst:সহঅ}} expands to."""
        done_tpl = self.texts.get("wiki.done_template")
        archive_tpl = self.texts.get("wiki.archive_template")
        for name, add in ((done_tpl, self.parser.add_decision_templates),
                          (archive_tpl, self.parser.add_archive_templates)):
            try:
                aliases = self._template_aliases(name)
                add(aliases)
                log.info("Aliases of {{%s}}: %s", name, ", ".join(aliases))
            except APIError as exc:
                log.warning("Could not load redirects of {{%s}}: %s", name, exc)
        try:
            data = self.api.post(action="parse", title=self.page_title,
                                 text=f"{{{{subst:{archive_tpl}}}}}",
                                 contentmodel="wikitext", pst="1", onlypst="1")
            expanded = data["parse"]["text"]
            if isinstance(expanded, dict):
                expanded = expanded.get("*", "")
            self._learn_archive_marker(expanded)
        except (APIError, KeyError) as exc:
            log.warning("Could not expand {{subst:%s}}: %s", archive_tpl, exc)

    def _template_aliases(self, name: str):
        data = self.api.get(action="query", redirects="1", prop="redirects",
                            rdlimit="max", titles=f"Template:{name}")
        titles = []
        for page in data["query"].get("pages", []):
            titles.append(page["title"])
            titles += [r["title"] for r in page.get("redirects", [])]
        return [re.sub(r"^[^:]+:", "", t) for t in titles]

    def _learn_archive_marker(self, expanded: str) -> None:
        generic = {g.lower() for g in self.texts.get("detection.generic_templates")}
        code = mwparserfromhell.parse(expanded)
        tpls = [str(t.name).strip() for t in code.filter_templates(recursive=True)]
        tpls = [t for t in tpls if not t.lower().startswith("subst:")
                and t.lower() not in generic]
        if tpls:
            self.parser.add_archive_templates(tpls)
        # When the template leaves only text/a comment, remember its longest
        # plain fragment (no links, templates or digits) as a text marker.
        skeleton = signature_re().sub(" ", expanded)
        skeleton = re.sub(r"\[\[.*?\]\]|\{\{.*?\}\}|<!--|-->|<[^>]*>", "\n",
                          skeleton, flags=re.S)
        pieces = [p.strip(" \t-–—:;,.()") for p in re.split(r"[0-9০-৯\n|]+", skeleton)]
        pieces = [p for p in pieces if len(p) >= 12 and not re.search(r"[\[\]{}=:]", p)]
        if pieces:
            marker = max(pieces, key=len)
            self.parser.add_archive_phrases([marker])
            log.info("Archive marker phrase: %r", marker)
        log.info("{{subst:%s}} expands to: %r (archive templates learned: %s)",
                 self.texts.get("wiki.archive_template"), expanded, tpls)

    # ------------------------------------------------------------------ state
    def _load_state(self) -> Dict[str, dict]:
        try:
            with open(self.cfg.state_file, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {}

    def _save_state(self) -> None:
        tmp = self.cfg.state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.state, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, self.cfg.state_file)

    def _first_seen(self, key: str, now: datetime) -> datetime:
        entry = self.state.setdefault(key, {})
        if "first_seen" not in entry:
            entry["first_seen"] = now.isoformat()
        return datetime.fromisoformat(entry["first_seen"])

    # ------------------------------------------------------------------ wiki
    def fetch_page(self) -> PageRevision:
        data = self.api.get(action="query", prop="revisions", titles=self.page_title,
                            rvprop="ids|timestamp|content", rvslots="main")
        page = data["query"]["pages"][0]
        if page.get("missing"):
            raise APIError("missingtitle", self.page_title)
        rev = page["revisions"][0]
        return PageRevision(rev["slots"]["main"]["content"], rev["revid"],
                            rev["timestamp"], data["curtimestamp"])

    def run_allowed(self) -> bool:
        if not self.cfg.run_page:
            return True
        data = self.api.get(action="query", prop="revisions", titles=self.cfg.run_page,
                            rvprop="content", rvslots="main")
        page = data["query"]["pages"][0]
        if page.get("missing"):
            return False
        content = page["revisions"][0]["slots"]["main"]["content"].strip().lower()
        return any(ok.lower() in content for ok in self.texts.get("wiki.run_page_ok"))

    def save(self, rev: PageRevision, new_text: str, summary: str) -> bool:
        if self.cfg.dry_run:
            log.info("[DRY RUN] would save with summary: %s", summary)
            return True
        try:
            result = self.api.post(
                action="edit", title=self.page_title, text=new_text,
                summary=summary, bot="1", nocreate="1", watchlist="nochange",
                baserevid=str(rev.revid), basetimestamp=rev.timestamp,
                starttimestamp=rev.start_timestamp,
                token=self.api.csrf_token(),
                **{"assert": self.cfg.assert_mode},
            )
        except APIError as exc:
            if exc.code == "editconflict":
                log.warning("Edit conflict, will retry with fresh text")
                return False
            if exc.code == "assertbotfailed":
                # Seen live on 27 Nov 2026: the bot retried the same edit
                # every 5 minutes for hours. The account (ShakilBoT, branded
                # AdminHelperBot) must have the bot right for assert=bot;
                # without it no edit can succeed, so say so plainly and let
                # loop() back off instead of spinning.
                log.error("Bot account lacks the bot right (assertbotfailed); "
                          "edits cannot succeed with assert=%s. Check the "
                          "bot flag for the logged-in account.",
                          self.cfg.assert_mode)
            raise
        edit = result.get("edit", {})
        if edit.get("result") != "Success":
            raise APIError("edit-failed", str(edit))
        log.info("Saved revision %s", edit.get("newrevid"))
        return True

    # ------------------------------------------------------------------ run
    def run_once(self) -> Optional[datetime]:
        """Process the noticeboard once. Returns the next time a WAIT is due."""
        # Heading-name lookups are only deduplicated within one run; clear
        # the cache each run so it cannot grow unbounded over days of
        # continuous running (one contributor to the 30 Nov 2026 exit 137).
        self._missing_cache.clear()
        if not self.run_allowed():
            log.warning("Run page %s does not allow editing; skipping", self.cfg.run_page)
            return None
        statuses: Dict[str, AccountStatus] = {}
        next_due: Optional[datetime] = None
        edits = 0
        conflicts = 0
        while True:
            rev = self.fetch_page()
            now = self.api.now()
            requests_ = [r for r in self.parser.parse(rev.text) if not r.is_archived
                         and (r.is_decided or (r.accounts and r.report_time))]
            open_ = [r for r in requests_ if not r.is_decided]
            self._confirm_heading_accounts(open_)
            requests_ = [r for r in requests_ if r.is_decided or r.accounts]
            missing = [a for r in open_ for a in r.accounts if a.name not in statuses]
            if missing:
                statuses.update(self.checker.fetch(missing))
                now = self.api.now()

            action: Optional[tuple] = None
            next_due = None
            live_keys = set()
            for info in requests_:
                live_keys.add(info.key)
                first_seen = self.state.get(info.key, {}).get("first_seen")
                decision = evaluate(info, statuses, now, self.cfg,
                                    datetime.fromisoformat(first_seen) if first_seen else None)
                if decision.needs_first_seen:
                    self._first_seen(info.key, now)
                log.info("[%s] %s -> %s (%s)%s", info.section.title,
                         ", ".join(a.name for a in info.accounts), decision.kind,
                         decision.reason,
                         f", due {decision.due:%Y-%m-%d %H:%M:%S}Z" if decision.due else "")
                if decision.kind == WAIT and decision.due:
                    next_due = decision.due if next_due is None else min(next_due, decision.due)
                if decision.kind in (DONE, STALE, ARCHIVE) and action is None \
                        and info.key not in self._dry_handled:
                    action = (info, decision)
            self.state = {k: v for k, v in self.state.items() if k in live_keys}
            self._save_state()

            if action is None or edits >= self.cfg.max_edits_per_run:
                return next_due
            info, decision = action
            if decision.kind == ARCHIVE:
                reply = messages.archive_only_text(self.cfg)
                summary = messages.archive_only_summary(info, self.cfg)
            elif decision.kind == DONE:
                reply = messages.done_text(decision, self.cfg)
                summary = messages.done_summary(info.section.title, decision, self.cfg)
            else:
                reply = messages.stale_text(decision, self.cfg)
                summary = messages.stale_summary(info.section.title, decision, self.cfg)
            new_text = insert_reply(rev.text, info.section, reply)
            log.info("Marking [%s] as %s\n  reply: %s\n  summary: %s",
                     info.section.title, decision.kind, reply.replace("\n", " ⏎ "), summary)
            if self.save(rev, new_text, summary):
                edits += 1
                if self.cfg.dry_run:
                    self._dry_handled.add(info.key)
            else:
                conflicts += 1
                if conflicts > 5:
                    log.error("Too many edit conflicts; giving up this round")
                    return next_due
                time.sleep(3)

    def _confirm_heading_accounts(self, requests_) -> None:
        """Keep plain-text heading names only if every one of them exists.

        "বাধাদানের অনুরোধ: Mr. Souraj ও Mr. Ranju Maity" is trusted only when
        both accounts exist; if any piece is not an account the heading was
        not a clean list of names, so all heading names are dropped.
        """
        unknown = [a.name for r in requests_ for a in r.accounts
                   if a.from_heading_text and a.name not in self._missing_cache]
        if unknown:
            missing = self.checker.missing_accounts(unknown)
            for name in unknown:
                self._missing_cache[name] = name in missing
        for r in requests_:
            heading = [a for a in r.accounts if a.from_heading_text]
            if any(self._missing_cache.get(a.name, True) for a in heading):
                if heading:
                    log.info("[%s] heading names %s not all existing accounts; ignored",
                             r.section.title, [a.name for a in heading])
                r.accounts = [a for a in r.accounts if not a.from_heading_text]

    def loop(self) -> None:
        """Run forever, surviving a single bad run instead of dying on it.

        The 30 Nov 2026 pod died with exit 137 (SIGKILL, usually OOM) and
        the 1 Dec 2026 pod with exit 255, both with no traceback in the
        log: the process stopped abruptly, outside the old ``try`` around
        ``run_once()``. So the whole iteration -- clock reads, wake-up
        maths and logging -- is guarded here, and ``run_once()`` failures
        are caught as ``BaseException`` (except ``KeyboardInterrupt``), so
        a fatal exit such as ``SystemExit`` cannot kill a continuous job.
        Only the actual ``time.sleep()`` is left unguarded, so Ctrl+C and
        the test harness that stops the loop by raising from sleep still
        work. On failure the bot backs off (up to 30 min, and a full
        30 min for ``assertbotfailed``, where retrying every 5 min is
        useless); on success the timing is exactly as before.
        """
        interval = timedelta(minutes=self.cfg.check_interval_minutes)
        failures = 0
        while True:
            sleep_for = 60.0
            try:
                started = self.api.now()
                failed: Optional[BaseException] = None
                next_due: Optional[datetime] = None
                try:
                    next_due = self.run_once()
                except KeyboardInterrupt:
                    raise
                except BaseException as exc:  # noqa: BLE001 - keep alive
                    failed = exc
                    log.exception("Run failed")
                if failed is None:
                    failures = 0
                    next_tick = started + interval
                    wake = next_tick
                    if next_due is not None and next_due < next_tick:
                        wake = next_due + timedelta(seconds=5)
                    sleep_for = max(15.0, (wake - self.api.now()).total_seconds())
                else:
                    failures += 1
                    if isinstance(failed, APIError) and failed.code == "assertbotfailed":
                        sleep_for = 1800.0
                        log.error("Pausing edits for 30 minutes: bot right "
                                  "missing (assertbotfailed)")
                    else:
                        sleep_for = min(1800.0, 60.0 * (2 ** min(failures - 1, 4)))
                log.info("Next check at %s (in %.0fs)",
                         (self.api.now() + timedelta(seconds=sleep_for)).strftime("%H:%M:%S"),
                         sleep_for)
            except KeyboardInterrupt:
                raise
            except BaseException:  # noqa: BLE001 - keep alive
                log.exception("Loop iteration failed; retrying in 60s")
                sleep_for = 60.0
            time.sleep(sleep_for)
