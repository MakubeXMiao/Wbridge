"""Machine-enforced inbox ownership and worker reply handoff.

The Hook and workers share the receipt -> claim lock order.  A lease is a
batch capability, not proof that a platform worker ran.  Queue admission is
not delivery: failed/uncertain batches remain visible for manual handling.
"""
import argparse
from contextlib import contextmanager
import fcntl
import json
import math
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import time
import uuid

from . import delivery_failures
from .store import (Store, atomic_write_json, atomic_write_text, load_json,
                    message_receipt_lock, safe_message_id)
from .runtime_logs import (append_supervision_event, launch_logged_service,
                           maintain_runtime_logs)

FIRST_STALE = 180
STARTED_STALE = 700
REWAKE_MAX = 3
# The 180s window is for an event that has not started. A running worker must
# make real progress and renew; a detached timer must never keep it alive.
WORKER_LEASE_SECONDS = 90
RENEW_EVERY_SECONDS = 30
WORKER_MAX_SECONDS = 570  # local begin-based cap; the platform can kill earlier


@contextmanager
def file_lock(path, nonblocking=False):
    os.makedirs(os.path.dirname(str(path)), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


class WorkerState:
    def __init__(self, base, state_dir, clock=time.time):
        self.store = Store(base)
        self.state = Path(state_dir)
        self.state.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.claim_path = self.state / "wechat_inbox_claimed.txt"
        self.claim_lock = self.state / "wechat_inbox_claimed.lock"
        self.seen_path = self.state / "wechat_inbox_seen.txt"
        self.started = self.state / "wechat_worker_started"
        self.started.mkdir(exist_ok=True)
        self.rewake_path = self.state / "wechat_inbox_rewake.json"
        self.notice_path = self.state / "wechat_notices.json"
        self.batch_dir = Path(self.store.state_dir) / "reply_batches"
        self.batch_dir.mkdir(exist_ok=True)

    @contextmanager
    def locked(self):
        with message_receipt_lock(self.store):
            with file_lock(self.claim_lock):
                yield

    def _seen(self):
        try:
            return self.seen_path.read_text().splitlines()
        except FileNotFoundError:
            return []

    def _claims(self):
        claims = {}
        try:
            lines = self.claim_path.read_text().splitlines()
        except FileNotFoundError:
            lines = []
        for line in lines:
            fields = line.split()
            if len(fields) < 2:
                continue
            try:
                mid = safe_message_id(fields[0])
                first = int(fields[1])
                last = int(fields[2]) if len(fields) > 2 else first
            except (ValueError, TypeError):
                continue
            claims[mid] = {"first": first, "last": last,
                           "lease": fields[3] if len(fields) > 3 else "legacy"}
            if len(fields) >= 6 and fields[4] in ("event", "worker"):
                try:
                    claims[mid].update(kind=fields[4], started_at=int(fields[5]))
                except ValueError:
                    claims.pop(mid, None)
        return claims

    def _write_claims(self, claims):
        atomic_write_text(str(self.claim_path), "".join(
            "%s %d %d %s%s\n" % (mid, row["first"], row["last"], row["lease"],
                " %s %d" % (row["kind"], row["started_at"]) if "kind" in row else "")
            for mid, row in sorted(claims.items())))

    def _deadline(self, mid, row):
        if row.get("kind") == "worker":
            return min(row["last"] + WORKER_LEASE_SECONDS,
                       row["started_at"] + WORKER_MAX_SECONDS)
        if row.get("kind") == "event":
            return row["last"] + FIRST_STALE
        # Upgrade legacy rows conservatively: a marker is not a heartbeat.
        marker = self.started / (mid + ".started")
        if marker.exists():
            return min(marker.stat().st_mtime + WORKER_LEASE_SECONDS,
                       row["first"] + STARTED_STALE)
        return row["last"] + FIRST_STALE

    def _alive(self, mid, row):
        return bool(row) and self.clock() < self._deadline(mid, row)

    def _records(self):
        records = {}
        for path in Path(self.store.inbox_dir).glob("*.json"):
            record = load_json(str(path), {}) or {}
            if not isinstance(record, dict) or not record.get("from_user_id"):
                continue
            try:
                mid = safe_message_id(record.get("message_id"))
            except (TypeError, ValueError):
                continue
            if mid == path.stem:
                records[mid] = dict(record, message_id=mid)
        return records

    @staticmethod
    def _order(record):
        at = record.get("received_at", 0)
        return (at if isinstance(at, (int, float)) else 0, str(record["message_id"]))

    def _trace(self, stage, ids, **fields):
        try:
            print("latency " + json.dumps(dict(stage=stage, at=self.clock(),
                  message_ids=ids, count=len(ids), **fields)), file=sys.stderr)
        except Exception:
            # Observability must not break ownership or an admitted reply.
            pass

    def _batch(self, claims, lease, records=None):
        records = records if records is not None else self._records()
        messages = sorted((record for mid, record in records.items()
                           if claims.get(mid, {}).get("lease") == lease and
                           self._alive(mid, claims[mid])), key=self._order)
        ids = [record["message_id"] for record in messages]
        if not ids:
            return {"lease": lease, "owned": [], "messages": [], "error": "lease_lost"}
        from .attachment_runtime import capabilities
        return {"lease": lease, "owned": ids, "messages": messages,
                "capabilities": capabilities(self.store.base),
                "to": messages[-1]["from_user_id"],
                "context": messages[-1].get("context_token", ""),
                "expires_at": min(self._deadline(mid, claims[mid]) for mid in ids),
                "hard_deadline": min(claims[mid].get("started_at", claims[mid]["first"])
                                     + WORKER_MAX_SECONDS for mid in ids),
                "renew_after_seconds": RENEW_EVERY_SECONDS}

    def _collect(self, claims, lease, sender, template, records):
        """Join arrivals to the sender's owner, never split an active worker."""
        added = []
        rw = self._rewakes()
        recovered = False
        for mid, record in records.items():
            if record["from_user_id"] != sender or self._receipt(mid).get("status") == "complete":
                continue
            if self.covered(mid):
                continue
            previous = claims.get(mid)
            if (previous and previous["lease"] != lease and
                    previous.get("kind") != "event" and self._alive(mid, previous)):
                continue
            if previous and previous["lease"] != lease and not self._alive(mid, previous):
                retry = rw.get(mid, {"count": 0, "last": 0})
                if retry["count"] >= REWAKE_MAX:
                    continue
                rw[mid] = {"count": retry["count"] + 1, "last": int(self.clock())}
                recovered = True
            if not previous or previous["lease"] != lease:
                added.append(mid)
            claims[mid] = dict(template, lease=lease)
        if recovered:
            atomic_write_json(str(self.rewake_path), rw)
        return added

    def _rewakes(self):
        rows = load_json(str(self.rewake_path))
        if rows is None:
            rows = {}
            # One-time migration preserves the existing three-rewake budget.
            try:
                legacy = (self.state / "wechat_inbox_rewake.txt").read_text().splitlines()
            except FileNotFoundError:
                legacy = []
            for line in legacy:
                fields = line.split()
                if len(fields) >= 3:
                    rows[fields[0]] = {"count": fields[1], "last": fields[2]}
        normalized = {}
        if not isinstance(rows, dict):
            return normalized
        for key, row in rows.items():
            try:
                normalized[safe_message_id(key)] = {
                    "count": min(REWAKE_MAX, max(0, int(row["count"]))),
                    "last": max(0, int(row["last"]))}
            except (ValueError, TypeError, KeyError):
                continue
        return normalized

    def _receipt(self, mid):
        return load_json(os.path.join(self.store.receipts_dir, mid + ".json"), {}) or {}

    def _complete(self, ids, claims):
        """Caller holds both locks. Commit receipt before deleting any inbox."""
        seen = self._seen()
        known = set(seen)
        for mid in ids:
            receipt = self._receipt(mid)
            if not receipt.get("from_user_id"):
                record = load_json(os.path.join(self.store.inbox_dir, mid + ".json"), {}) or {}
                if (not isinstance(record, dict) or
                        safe_message_id(record.get("message_id")) != mid or
                        not record.get("from_user_id")):
                    raise ValueError("cannot complete without matching inbox identity: " + mid)
                receipt["from_user_id"] = record["from_user_id"]
            receipt.update(message_id=mid, status="complete", completed_at=self.clock())
            atomic_write_json(os.path.join(self.store.receipts_dir, mid + ".json"), receipt)
            if mid not in known:
                seen.append(mid)
                known.add(mid)
            for path in (Path(self.store.inbox_dir) / (mid + ".json"),
                         self.started / (mid + ".started")):
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
            claims.pop(mid, None)
        # Every writer and the pruning reader use claim_lock, so neither inode
        # replacement nor truncation can lose an in-flight helper append.
        atomic_write_text(str(self.seen_path), "\n".join(seen) + ("\n" if seen else ""))
        self._write_claims(claims)

    def covered(self, mid):
        """Return explicit queue/registry status, never count failed as sent."""
        from .attachment_runtime import covered_attachment
        attachment = covered_attachment(self.store, mid)
        if attachment:
            return attachment
        for status, directory in (("failed", self.store.failed_dir),
                                  ("pending", self.store.pending_dir),
                                  ("sending", self.store.sending_dir),
                                  ("sent", self.store.sent_dir)):
            for path in Path(directory).glob("*.json"):
                job = load_json(str(path), {}) or {}
                if not isinstance(job, dict):
                    continue
                ids = job.get("covers_message_ids") or [job.get("message_id") or path.stem]
                if mid in [str(x) for x in ids]:
                    return {"status": status, "job": path.name}
        # A durable batch registry covers the rename windows between queue
        # directories. 'prepared' is deliberately not treated as enqueued.
        for path in self.batch_dir.glob("*.json"):
            batch = load_json(str(path), {}) or {}
            if isinstance(batch, dict) and mid in batch.get("covers_message_ids", []):
                return {"status": "queued" if batch.get("admitted") else "uncertain",
                        "job": batch.get("job_name", path.name)}
        return None

    def claim(self, ids, lease=None):
        """Compatibility/manual entry. Workers use begin/refresh instead."""
        supplied_lease = lease is not None
        lease = lease or uuid.uuid4().hex
        if not lease or any(c.isspace() for c in lease):
            raise ValueError("invalid lease")
        result = {"lease": lease, "claimed": [], "owned": [], "skipped": {}}
        with self.locked():
            claims, seen = self._claims(), set(self._seen())
            records = self._records()
            owned_rows = [(mid, row) for mid, row in claims.items() if row["lease"] == lease]
            if ((supplied_lease and not owned_rows) or
                    any(not self._alive(mid, row) or row.get("kind") != "worker"
                        for mid, row in owned_rows)):
                result["skipped"] = {safe_message_id(mid): "lease_lost" for mid in ids}
                return result
            now = int(self.clock())
            template = dict(owned_rows[0][1]) if owned_rows else {
                "first": now, "last": now, "lease": lease, "kind": "worker", "started_at": now}
            for value in ids:
                mid = safe_message_id(value)
                if mid in seen or self._receipt(mid).get("status") == "complete":
                    result["skipped"][mid] = "complete"
                    continue
                if mid not in records:
                    result["skipped"][mid] = "missing"
                    continue
                coverage = self.covered(mid)
                if coverage:
                    result["skipped"][mid] = coverage["status"]
                    continue
                previous = claims.get(mid)
                if previous:
                    if previous["lease"] == lease:
                        result["owned"].append(mid)
                    else:
                        result["skipped"][mid] = "claimed"
                    continue
                sender = records[mid]["from_user_id"]
                if any(other in records and records[other]["from_user_id"] == sender and
                       row["lease"] != lease and self._alive(other, row)
                       for other, row in claims.items()):
                    result["skipped"][mid] = "sender_busy"
                    continue
                if owned_rows and any(records.get(other, {}).get("from_user_id") != sender
                                      for other, _ in owned_rows):
                    result["skipped"][mid] = "different_sender"
                    continue
                claims[mid] = dict(template)
                atomic_write_text(str(self.started / (mid + ".started")), str(now))
                result["claimed"].append(mid)
                owned_rows.append((mid, claims[mid]))
            self._write_claims(claims)
        return result

    def adopt(self, ids, lease):
        """Consume one event and return its sender's entire available batch."""
        # Consume the event capability once. Duplicate platform deliveries of
        # the same payload cannot both start workers under the public lease.
        result = {"lease": uuid.uuid4().hex, "owned": [], "skipped": {}, "covered": {}}
        with self.locked():
            claims, records = self._claims(), self._records()
            complete = []
            eligible = []
            for value in ids:
                mid = safe_message_id(value)
                if self._receipt(mid).get("status") == "complete":
                    result["skipped"][mid] = "complete"
                    continue
                row = claims.get(mid, {})
                if (row.get("lease") != lease or row.get("kind") == "worker" or
                        not self._alive(mid, row)):
                    result["skipped"][mid] = "lease_lost"
                    continue
                coverage = self.covered(mid)
                if coverage:
                    result["covered"][mid] = coverage
                    if coverage["status"] in ("pending", "sending", "sent", "queued"):
                        complete.append(mid)
                    continue
                if mid not in records:
                    result["skipped"][mid] = "missing"
                    continue
                eligible.append(mid)
            senders = {records[mid]["from_user_id"] for mid in eligible}
            if len(senders) > 1:
                raise ValueError("one worker batch must have one sender")
            if eligible:
                sender = senders.pop()
                busy = any(mid in records and records[mid]["from_user_id"] == sender and
                           row["lease"] != lease and row.get("kind") != "event" and
                           self._alive(mid, row) for mid, row in claims.items())
                if busy:
                    result["skipped"].update({mid: "sender_busy" for mid in eligible})
                else:
                    now = int(self.clock())
                    wake_planned_at = min(claims[mid]["last"] for mid in eligible)
                    template = {"first": min(claims[mid]["first"] for mid in eligible),
                                "last": now, "lease": result["lease"],
                                "kind": "worker", "started_at": now}
                    self._collect(claims, result["lease"], sender, template, records)
                    for mid, row in claims.items():
                        if row["lease"] == result["lease"]:
                            atomic_write_text(str(self.started / (mid + ".started")), str(now))
                    result.update(self._batch(claims, result["lease"], records))
                    self._trace("adopted", result["owned"], worker_started_at=now,
                                wake_planned_at=wake_planned_at)
            self._complete(complete, claims)
        return result

    def begin(self, lease):
        # Discovery may race; adopt validates again under both locks.
        ids = [mid for mid, row in self._claims().items() if row["lease"] == lease]
        return self.adopt(ids, lease)

    def refresh(self, lease):
        """Renew only a live worker after real progress and collect arrivals."""
        with self.locked():
            claims, records = self._claims(), self._records()
            owned = [(mid, row) for mid, row in claims.items() if row["lease"] == lease]
            if not owned or any(row.get("kind") != "worker" or not self._alive(mid, row)
                                for mid, row in owned):
                return {"lease": lease, "owned": [], "messages": [], "error": "lease_lost"}
            senders = {records[mid]["from_user_id"] for mid, _ in owned if mid in records}
            if len(senders) != 1:
                raise ValueError("invalid sender batch")
            template = dict(owned[0][1], last=int(self.clock()))
            self._collect(claims, lease, senders.pop(), template, records)
            self._write_claims(claims)
            result = self._batch(claims, lease, records)
            self._trace("renewed", result["owned"], expires_at=result.get("expires_at"))
            return result

    def release(self, lease):
        """Explicitly relinquish a live worker on an actionable failure."""
        with self.locked():
            claims = self._claims()
            ids = [mid for mid, row in claims.items() if row["lease"] == lease]
            # Keep an expired claim, so the recovery budget is not reset.
            for mid in ids:
                claims[mid]["last"] = 0
                claims[mid]["kind"] = "event"
                claims[mid]["started_at"] = 0
                try:
                    (self.started / (mid + ".started")).unlink()
                except FileNotFoundError:
                    pass
            self._write_claims(claims)
            return {"released": ids}

    def complete(self, ids, lease):
        with self.locked():
            claims = self._claims()
            normalized = [safe_message_id(mid) for mid in ids]
            for mid in normalized:
                if self._receipt(mid).get("status") != "complete" and claims.get(mid, {}).get("lease") != lease:
                    raise ValueError("lease lost for " + mid)
                coverage = self.covered(mid)
                if self._receipt(mid).get("status") != "complete" and (
                        not coverage or coverage["status"] not in ("pending", "sending", "sent", "queued")):
                    raise ValueError("no admitted reply for " + mid)
            self._complete(normalized, claims)
        return {"completed": normalized}

    def reply(self, ids, text, lease, media_path=None):
        return self.enqueue_reply(ids, None, None, text, lease, media_path,
                                  collect_batch=True)

    def attachment_call(self, ids, lease, request):
        from .attachment_runtime import worker_call
        return worker_call(self, ids, lease, request)

    def context_for_batch(self, batch, cloud_binding=None):
        from .context_runtime import context_for_batch
        return context_for_batch(self, batch, cloud_binding)

    def reply_with_context(self, ids, text, lease, media_path=None, *, handle,
                           revision, basis=None):
        from .context_runtime import reply_with_context
        return reply_with_context(self, ids, text, lease, media_path,
                                  handle=handle, revision=revision, basis=basis)

    def attachment_call_with_context(self, ids, lease, request, *, handle,
                                     revision, basis=None):
        from .context_runtime import attachment_call_with_context
        return attachment_call_with_context(self, ids, lease, request,
                    handle=handle, revision=revision, basis=basis)

    def context_commit(self, capsule, delta):
        from .context_runtime import context_commit
        return context_commit(self, capsule, delta)

    def context_quote(self, batch, basis, entry_id, quote_index):
        from .context_runtime import context_quote
        return context_quote(self, batch, basis, entry_id, quote_index)

    def enqueue_reply(self, ids, to, context, text, lease, media_path=None,
                      collect_batch=False, _context_capture=None):
        normalized = list(dict.fromkeys(safe_message_id(mid) for mid in ids))
        if not normalized or (not to and not collect_batch) or not isinstance(text, str):
            raise ValueError("ids, recipient and a text string required")
        media = None
        if media_path is not None:
            from .attachment_runtime import is_catalog_original_path
            if is_catalog_original_path(self.store, media_path):
                raise ValueError("catalog originals require attachment ID reply")
            media = Path(os.path.expanduser(str(media_path))).resolve(strict=True)
            if not media.is_file():
                raise ValueError("media_path must be an existing regular file")
        if not text.strip() and media is None:
            raise ValueError("reply text or a regular media file required")
        with self.locked():
            claims, records = self._claims(), self._records()
            for mid in normalized:
                row = claims.get(mid, {})
                if (row.get("lease") != lease or row.get("kind") != "worker" or
                        not self._alive(mid, row)):
                    raise ValueError("lease lost for " + mid)
            if collect_batch:
                senders = {records.get(mid, {}).get("from_user_id") for mid in normalized}
                if len(senders) != 1 or None in senders:
                    raise ValueError("invalid sender batch")
                template = dict(claims[normalized[0]])
                self._collect(claims, lease, senders.pop(), template, records)
                batch = self._batch(claims, lease, records)
                self._write_claims(claims)
                if set(normalized) != set(batch["owned"]):
                    return dict(batch, error="needs_refresh")
                normalized, to, context = batch["owned"], batch["to"], batch["context"]
            for mid in normalized:
                coverage = self.covered(mid)
                if coverage:
                    raise ValueError("reply already registered for %s (%s)" % (mid, coverage["status"]))
                record = load_json(os.path.join(self.store.inbox_dir, mid + ".json"), {})
                if not isinstance(record, dict) or record.get("from_user_id") != to:
                    raise ValueError("recipient does not match owned inbox")
            from . import attachment_runtime
            reply_scope = None
            if attachment_runtime.active(self.store):
                reply_scope = attachment_runtime.current_scope(self.store, to)
                if any(records.get(mid, {}).get("login_epoch") != reply_scope["login_epoch"]
                       for mid in normalized):
                    raise ValueError("worker login epoch changed")
            # Disk inspection can be slow on a busy state directory. Never
            # publish after the deadline merely because validation began early.
            if any(not self._alive(mid, claims[mid]) for mid in normalized):
                raise ValueError("lease lost before publication")
            latest = normalized[-1]
            name = latest + ".json"
            job = {"message_id": latest, "to_user_id": to, "context_token": context,
                   "text": text, "covers_message_ids": normalized,
                   "enqueued_at": self.clock(), "client_key": "worker:" + latest,
                   "worker_started_at": min(claims[mid]["started_at"] for mid in normalized)}
            if reply_scope is not None:
                job["login_epoch"] = reply_scope["login_epoch"]
            received = [records[mid].get("received_at") for mid in normalized if mid in records]
            received = [at for at in received if isinstance(at, (int, float))]
            if received:
                job["received_at"] = min(received)
            if media is not None:
                # The sender owns upload/type/size checks. Keep the exact path
                # in the same private immutable task as its caption/identity.
                job["media_path"] = str(media)
            registry = {"covers_message_ids": normalized, "job_name": name,
                        "job": job, "admitted": False, "phase": "prepared"}
            registry_path = self.batch_dir / name
            # Register before publication. A crash here is explicitly uncertain,
            # so recovery cannot silently manufacture a second reply.
            atomic_write_json(str(registry_path), registry)
            registry["phase"] = "publishing"
            atomic_write_json(str(registry_path), registry)
            atomic_write_json(os.path.join(self.store.pending_dir, name), job)
            registry["admitted"] = True
            registry["phase"] = "admitted"
            atomic_write_json(str(registry_path), registry)
            if _context_capture is not None:
                try:
                    _context_capture(reply_scope, [records[mid] for mid in normalized],
                        {"kind": "reply", "job_id": latest, "group_id": None}, text)
                except Exception:
                    pass
            self._complete(normalized, claims)
            self._trace("enqueued", normalized, job_id=latest,
                        enqueued_at=job["enqueued_at"],
                        worker_started_at=job["worker_started_at"],
                        received_at=job.get("received_at"))
        return {"queued": name, "covers_message_ids": normalized, "completed": normalized}

    def recover_prepared(self, job_name):
        """Recreate only a batch proven never published; unknown sends stop."""
        if not job_name.endswith(".json") or safe_message_id(job_name[:-5]) + ".json" != job_name:
            raise ValueError("invalid job name")
        with self.locked():
            path = self.batch_dir / job_name
            batch = load_json(str(path), {}) or {}
            if batch.get("phase") != "prepared" or batch.get("admitted"):
                raise ValueError("publication may have started; manual reconciliation required")
            for directory in (self.store.pending_dir, self.store.sending_dir,
                              self.store.sent_dir, self.store.failed_dir):
                if (Path(directory) / job_name).exists():
                    raise ValueError("job already present; do not republish")
            job = batch.get("job")
            if not isinstance(job, dict) or not job.get("client_key"):
                raise ValueError("missing fixed prepared task identity")
            from .attachment_runtime import is_catalog_original_path
            if is_catalog_original_path(self.store, job.get("media_path")):
                raise ValueError("catalog originals require attachment ID reply")
            batch["phase"] = "publishing"
            atomic_write_json(str(path), batch)
            atomic_write_json(os.path.join(self.store.pending_dir, job_name), job)
            batch.update(phase="admitted", admitted=True)
            atomic_write_json(str(path), batch)
            self._complete(batch["covers_message_ids"], self._claims())
        return {"recovered": job_name, "client_key": job["client_key"]}

    def prune_seen(self):
        with self.locked():
            seen = self._seen()
            known = set(seen)
            # Public maintenance must preserve the same legacy migration as
            # plan(): a replayed, already-consumed inbox must gain a permanent
            # sender-bound receipt before its old seen row can be evicted.
            completed = []
            for path in Path(self.store.inbox_dir).glob("*.json"):
                try:
                    mid = safe_message_id(path.stem)
                except (TypeError, ValueError):
                    continue
                if mid in known or self._receipt(mid).get("status") == "complete":
                    completed.append(mid)
            if completed:
                self._complete(completed, self._claims())
                seen = self._seen()
            if len(seen) > 5000:
                atomic_write_text(str(self.seen_path), "\n".join(seen[-2000:]) + "\n")
            return {"before": len(seen), "after": min(len(seen), 2000) if len(seen) > 5000 else len(seen)}

    def _notice(self, notices, key, now):
        row = notices.get(key, {})
        if now < row.get("next_attempt_at", 0):
            return False
        attempts = int(row.get("attempts", 0)) + 1
        cooldown = max(1, int(os.environ.get("WECHAT_NOTICE_RETRY_SECONDS", "600")))
        budget = max(1, int(os.environ.get("WECHAT_NOTICE_RETRY_BUDGET", "3")))
        # No delivery ACK contract is known. Keep unconfirmed and periodically
        # retry with bounded bursts, rather than latching 'notified' forever.
        delay = cooldown if attempts % budget else max(cooldown, 3600)
        row.update(attempts=attempts, last_attempt_at=now,
                   next_attempt_at=now + delay, confirmed=False)
        notices[key] = row
        return True

    def notice_result(self, keys, accepted):
        with self.locked():
            rows = load_json(str(self.notice_path), {}) or {}
            delivery_failures.record_notice_result(self.store.base, keys, accepted)
            matching = [key for key in keys if key in rows]
            for key in matching:
                rows[key]["last_runtime_accepted"] = bool(accepted)
            if matching:
                atomic_write_json(str(self.notice_path), rows)

    def plan(self, serve_alive=True):
        now = int(self.clock())
        with self.locked():
            claims, seen = self._claims(), self._seen()
            rw = self._rewakes()
            notices = load_json(str(self.notice_path), {}) or {}
            # Keep legacy attempts until the original dead letters can be
            # matched, including when relogin/serve-down takes precedence.
            active_notices = {key for key in notices if key.startswith("failed:")}
            result = {"decision": "silent", "reason": "no new wechat messages", "payload": {}}

            def notice(reason, keys, payload):
                active_notices.update(keys)
                eligible = [key for key in keys if self._notice(notices, key, now)]
                if eligible:
                    return {"decision": "wake", "reason": reason,
                            "payload": dict(payload, notice_keys=eligible)}
                return {"decision": "silent", "reason": reason + " cooling down", "payload": {}}

            if Path(self.store.needs_relogin_path).exists():
                result = notice("wechat_relogin_needed", ["relogin"], {"reason": "NEEDS_RELOGIN flag present"})
            elif not Path(self.store.session_path).exists():
                result["reason"] = "not logged in yet"
            elif not serve_alive:
                result = notice("wechat_serve_down", ["serve_down"], {"reason": "serve restart failed"})
            else:
                try:
                    eligible_failed, migrated = delivery_failures.plan_first_notices(
                        self.store.base, notices, now)
                    active_notices.difference_update(migrated)
                except (OSError, ValueError):
                    # Failed alert storage cannot take ownership of the inbox.
                    print("dead_letter_review_unavailable", file=sys.stderr)
                    eligible_failed = []
                if eligible_failed:
                    # An alert must not consume/revoke a message lease when
                    # its message wake will not be emitted in this round.
                    notices = {key: row for key, row in notices.items() if key in active_notices}
                    atomic_write_json(str(self.notice_path), notices)
                    return {"decision": "wake", "reason": "wechat_dead_letter",
                            "payload": {"failed_files": [name for name, _ in eligible_failed],
                                        "notice_keys": [key for _, key in eligible_failed]}}
                # Clean completed/redelivered inbox under the receiver's lock.
                candidates = []
                for path in sorted(Path(self.store.inbox_dir).glob("*.json")):
                    try:
                        mid = safe_message_id(path.stem)
                    except (ValueError, TypeError):
                        continue
                    if self._receipt(mid).get("status") == "complete" or mid in seen:
                        self._complete([mid], claims)
                        continue
                    candidates.append((mid, str(path)))
                present = {mid for mid, _ in candidates}
                claims = {mid: row for mid, row in claims.items() if mid in present}
                rw = {mid: row for mid, row in rw.items() if mid in present}
                for path in self.started.glob("*.started"):
                    if path.stem not in present:
                        path.unlink()
                new, rewoken, stuck = [], [], []
                records = self._records()
                available = {}
                for mid, path in candidates:
                    coverage = self.covered(mid)
                    if coverage and coverage["status"] in ("pending", "sending", "sent", "queued"):
                        self._complete([mid], claims)
                        continue
                    if coverage:
                        if coverage["status"] in ("uncertain", "failed"):
                            # A restored inbox can outlive its dead letter.
                            # Keep that residue visible; failure/review is not
                            # admitted delivery and must not complete receipts.
                            stuck.append(mid + ".json")
                        continue
                    if mid in records:
                        available[mid] = path
                # One live owner per sender. New arrivals join its existing
                # deadline; receiving traffic is NOT worker progress.
                owners = {}
                for mid in sorted(available, key=lambda key: self._order(records[key])):
                    row = claims.get(mid)
                    if row and self._alive(mid, row):
                        sender = records[mid]["from_user_id"]
                        previous = owners.get(sender)
                        if previous is None or (row.get("kind") == "worker" and
                                                previous.get("kind") != "worker"):
                            owners[sender] = row
                waiting = {}
                for mid in sorted(available, key=lambda key: self._order(records[key])):
                    row = claims.get(mid)
                    if row and self._alive(mid, row):
                        continue
                    retry = rw.get(mid, {"count": 0, "last": 0})
                    if row and retry["count"] >= REWAKE_MAX:
                        stuck.append(mid + ".json")
                        continue
                    sender = records[mid]["from_user_id"]
                    owner = owners.get(sender)
                    if owner:
                        if row:
                            rw[mid] = {"count": retry["count"] + 1, "last": now}
                        claims[mid] = dict(owner)
                    else:
                        waiting.setdefault(sender, []).append(mid)
                lease = uuid.uuid4().hex
                selected = next(iter(waiting.values()), [])
                for mid in selected:
                    row = claims.get(mid)
                    if row:
                        retry = rw.get(mid, {"count": 0, "last": 0})
                        rw[mid] = {"count": retry["count"] + 1, "last": now}
                        rewoken.append(available[mid])
                    else:
                        new.append(available[mid])
                    claims[mid] = {"first": row["first"] if row else now,
                                   "last": now, "lease": lease,
                                   "kind": "event", "started_at": 0}
                    try:
                        (self.started / (mid + ".started")).unlink()
                    except FileNotFoundError:
                        pass
                if selected:
                    self._trace("wake_planned", selected, wake_planned_at=now)
                active_notices.update("stuck:" + name for name in stuck)
                if selected:
                    result = {"decision": "wake", "reason": "new_wechat_message",
                              "payload": {"files": new, "rewoken_files": rewoken,
                                          "message_ids": selected, "lease": lease,
                                          "base": self.store.base, "state_dir": str(self.state),
                                          "python": sys.executable}}
                    # A busy inbox must not starve an already-stuck alert.
                    inline = notice("wechat_stuck_message", ["stuck:" + name for name in stuck],
                                    {"stuck_files": stuck}) if stuck else None
                    if inline and inline["decision"] == "wake":
                        result["payload"].update(inline["payload"])
                elif stuck:
                    result = notice("wechat_stuck_message", ["stuck:" + name for name in stuck],
                                    {"stuck_files": stuck})
                self._write_claims(claims)
                atomic_write_json(str(self.rewake_path), rw)
                # Prune only while holding the same lock as every helper append.
                seen = self._seen()
                if len(seen) > 5000:
                    atomic_write_text(str(self.seen_path), "\n".join(seen[-2000:]) + "\n")
                stamp = self.state / "wechat_sent_prune.stamp"
                try:
                    last = float(stamp.read_text())
                except (OSError, ValueError):
                    last = 0
                if now - last >= 86400:
                    for path in Path(self.store.sent_dir).glob("*.json"):
                        try:
                            if now - path.stat().st_mtime > 30 * 86400:
                                path.unlink()
                        except FileNotFoundError:
                            pass
                    atomic_write_text(str(stamp), str(now))
            notices = {key: row for key, row in notices.items() if key in active_notices}
            atomic_write_json(str(self.notice_path), notices)
            return result


def process_identity(pid):
    """Return start epoch and command tokens; no PID-only fallback to kill."""
    if not isinstance(pid, int) or pid <= 1:
        return None
    try:
        os.kill(pid, 0)
        raw = Path("/proc/%d/cmdline" % pid)
        if raw.exists():
            tokens = [s.decode(errors="replace") for s in raw.read_bytes().split(b"\0") if s]
            stat = Path("/proc/%d/stat" % pid).read_text().rsplit(")", 1)[1].split()
            boot = next(int(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines() if line.startswith("btime "))
            start = boot + int(stat[19]) / os.sysconf("SC_CLK_TCK")
        else:
            # Used by portable offline tests / macOS; production Muse is Linux.
            import datetime
            import shlex
            env = dict(os.environ, LC_ALL="C")
            command = subprocess.check_output(["ps", "-p", str(pid), "-o", "command="], text=True, env=env).strip()
            tokens = shlex.split(command)
            started = subprocess.check_output(["ps", "-p", str(pid), "-o", "lstart="], text=True, env=env).strip()
            start = datetime.datetime.strptime(started, "%a %b %d %H:%M:%S %Y").timestamp()
        if not is_serve_command(tokens):
            return None
        return {"pid": pid, "start": start, "tokens": tokens}
    except (OSError, ValueError, IndexError, StopIteration, subprocess.SubprocessError):
        return None


def is_serve_command(tokens):
    """Check command positions, not an arbitrary argument containing a name."""
    if not tokens:
        return False
    if Path(tokens[0]).name == "wechat-bridge":
        return len(tokens) > 1 and tokens[1] == "serve"
    python = Path(tokens[0]).name.lower().startswith(("python", "pypy"))
    if not python:
        return False
    if len(tokens) > 2 and Path(tokens[1]).name == "wechat-bridge":
        return tokens[2] == "serve"
    return (len(tokens) > 3 and tokens[1] == "-m" and
            tokens[2] in ("wechat_bridge", "wechat_bridge.__main__") and tokens[3] == "serve")


SUPERVISION_REASONS = frozenset(("identity_unverified", "pid_missing_or_invalid", "clock_unavailable",
    "heartbeat_stale", "heartbeat_fresh", "startup_timeout", "startup_grace", "identity_changed",
    "stop_unconfirmed", "signal_failed", "spawn_failed", "spawn_unconfirmed", "service_ready", "child_exit"))
SUPERVISION_ACTIONS = frozenset(("keep", "defer", "term", "kill", "observe", "launch"))
SUPERVISION_RESULTS = frozenset(("healthy", "unknown", "requested", "stopped", "failed", "started"))


def _supervision_number(value):
    try:
        return (value if type(value) in (int, float) and math.isfinite(value)
                and 0 <= value <= 1e15 else None)
    except (ValueError, OverflowError):
        return None


def _supervision_event(store, now, reason, action, result, old=None, new=None, heartbeat=None):
    """A small fixed schema, never command tokens or exception strings."""
    try:
        if reason not in SUPERVISION_REASONS or action not in SUPERVISION_ACTIONS or result not in SUPERVISION_RESULTS:
            return
        def pid(row):
            value = row.get("pid") if isinstance(row, dict) else None
            return value if type(value) is int and value > 1 else None

        heartbeat = _supervision_number(heartbeat)
        at = _supervision_number(now)
        record = {"event": "serve_supervision", "schema_version": 1, "at": at,
                  "reason": reason, "action": action, "result": result,
                  "old_pid": pid(old), "old_start": _supervision_number(old.get("start")) if old else None,
                  "new_pid": pid(new), "new_start": _supervision_number(new.get("start")) if new else None,
                  "heartbeat_at": heartbeat,
                  "heartbeat_age_seconds": max(0, at - heartbeat) if at is not None and heartbeat is not None else None,
                  "exit_code": "unknown", "exit_signal": "unknown"}
        append_supervision_event(store.state_dir, record)
    except Exception:
        # Observability failures do not affect process or ownership decisions.
        pass


def supervise(base, executable, clock=time.time, identity=process_identity, sleep=time.sleep,
              cloud_binding=None):
    store = Store(base)
    try:
        from .context_runtime import recent_context_maintain
        recent_context_maintain(store, clock=clock, cloud_binding=cloud_binding)
    except Exception:
        pass
    # Healthy old services must not bypass maintenance. Their already-open log
    # FD is copy-trimmed in place; continuous bounds begin at a controlled start
    # using the pipe relay, never by killing a healthy process just for logs.
    try:
        maintain_runtime_logs(store.state_dir)
    except Exception:
        pass
    try:
        pid = int(Path(store.pid_path).read_text().strip())
    except (OSError, ValueError):
        pid = 0
    before = identity(pid)
    old = before
    stale, heartbeat = False, None
    now = clock()
    reason = "identity_unverified" if pid > 1 else "pid_missing_or_invalid"
    if before and _supervision_number(before.get("start")) is None:
        before = None
    if before:
        try:
            heartbeat = _supervision_number(float(Path(store.flusher_hb_path).read_text().strip()))
        except (OSError, ValueError):
            heartbeat = None
        # A previous process's heartbeat cannot condemn its replacement during
        # startup. Heartbeat age only applies after it belongs to this process.
        current_heartbeat = heartbeat is not None and heartbeat >= before["start"]
        if _supervision_number(now) is None:
            _supervision_event(store, now, "clock_unavailable", "keep", "unknown", old=old, heartbeat=heartbeat)
            return {"alive": True, "restarted": False}
        stale = (now - heartbeat > 120 if current_heartbeat else now - before["start"] > 180)
        reason = (("heartbeat_stale" if stale else "heartbeat_fresh") if current_heartbeat
                  else ("startup_timeout" if stale else "startup_grace"))
    if stale:
        checked = identity(pid)
        if checked != before:
            _supervision_event(store, now, "identity_changed", "defer", "unknown", old=old, new=checked, heartbeat=heartbeat)
            return {"alive": bool(checked), "restarted": False}
        try:
            os.kill(pid, signal.SIGTERM)
            _supervision_event(store, now, reason, "term", "requested", old=old, heartbeat=heartbeat)
            sleep(1)
            checked = identity(pid)
            if checked == before:
                os.kill(pid, signal.SIGKILL)
                _supervision_event(store, now, reason, "kill", "requested", old=old, heartbeat=heartbeat)
                sleep(0.1)
                checked = identity(pid)
            if checked:
                _supervision_event(store, now, "identity_changed" if checked != before else "stop_unconfirmed",
                                   "defer", "unknown", old=old, new=checked, heartbeat=heartbeat)
                return {"alive": True, "restarted": False}
            _supervision_event(store, now, reason, "observe", "stopped", old=old, heartbeat=heartbeat)
            before = None
        except OSError:
            _supervision_event(store, now, "signal_failed", "defer", "unknown", old=old, heartbeat=heartbeat)
            return {"alive": bool(identity(pid)), "restarted": False}
    if before:
        _supervision_event(store, now, reason, "keep", "healthy", old=old, new=before, heartbeat=heartbeat)
        return {"alive": True, "restarted": False}
    try:
        env = dict(os.environ, WECHAT_BRIDGE_DIR=base, TZ="Asia/Shanghai")
        launch_at = _supervision_number(clock())
        launch = launch_logged_service(executable, base, env)
        _supervision_event(store, now, reason, "launch", "requested", old=old, heartbeat=heartbeat)
        if launch["started"] is False:
            _supervision_event(store, now, "spawn_failed", "launch", "failed", old=old, heartbeat=heartbeat)
            return {"alive": False, "restarted": False}
        sleep(2)
        new_pid = int(Path(store.pid_path).read_text().strip())
        after = identity(new_pid)
        checked_at = _supervision_number(clock())
        new_start = _supervision_number(after.get("start")) if isinstance(after, dict) else None
        # macOS ps start times have one-second resolution. The acknowledged
        # child PID, finite recent start and current serve identity must agree.
        if (launch.get("started") is not True or new_pid != launch.get("child_pid")
                or not isinstance(after, dict) or after.get("pid") != new_pid
                or new_start is None or launch_at is None or checked_at is None
                or not launch_at - 1 <= new_start <= checked_at + 1):
            after = None
        _supervision_event(store, checked_at, "service_ready" if after else "spawn_unconfirmed",
                           "observe", "started" if after else "unknown", old=old, new=after, heartbeat=heartbeat)
        return {"alive": bool(after), "restarted": launch["started"] is True}
    except (OSError, ValueError):
        _supervision_event(store, now, "spawn_failed", "launch", "failed", old=old, heartbeat=heartbeat)
        return {"alive": False, "restarted": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default=os.environ.get("WECHAT_BRIDGE_DIR", os.path.expanduser("~/workspace/wechat-bridge")))
    parser.add_argument("--state-dir", default=os.environ.get("WECHAT_HOOK_STATE_DIR", os.path.expanduser("~/hooks/state")))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("attachment-capabilities")
    maintain = sub.add_parser("recent-context-maintain")
    for field in ("source-id", "case-id", "publisher-id"):
        maintain.add_argument("--cloud-" + field)
    attachment = sub.add_parser("attachment-call")
    attachment.add_argument("--ids", nargs="+", required=True)
    attachment.add_argument("--lease", required=True)
    attachment.add_argument("--request-file", required=True)
    for name in ("claim", "adopt", "complete"):
        p = sub.add_parser(name)
        p.add_argument("ids", nargs="+")
        p.add_argument("--lease", required=name != "claim")
    for name in ("begin", "refresh", "release"):
        p = sub.add_parser(name)
        p.add_argument("--lease", required=True)
    p = sub.add_parser("reply")
    p.add_argument("--ids", nargs="+", required=True)
    p.add_argument("--lease", required=True)
    text_args = p.add_mutually_exclusive_group()
    text_args.add_argument("--text")
    text_args.add_argument("--text-file")
    p.add_argument("--media-path")
    p = sub.add_parser("enqueue-reply")
    p.add_argument("--ids", nargs="+", required=True)
    for name in ("to", "context", "lease"):
        p.add_argument("--" + name, required=True)
    p.add_argument("--text-file")
    p.add_argument("--media-path")
    p = sub.add_parser("plan")
    p.add_argument("--serve-down", action="store_true")
    p = sub.add_parser("notice-result")
    p.add_argument("--keys", nargs="*", default=[])
    p.add_argument("--accepted", action="store_true")
    p = sub.add_parser("dead-letter-status", help="read private local dead-letter review metadata")
    p.add_argument("file")
    p = sub.add_parser("dead-letter-reconcile", help="record an explicit local maintenance decision")
    p.add_argument("file")
    p.add_argument("--sha256", required=True)
    p.add_argument("--decision", required=True, choices=("received", "discarded"),
                   help="received confirms the entire original reply, including all text chunks")
    sub.add_parser("prune-seen")
    p = sub.add_parser("recover-prepared")
    p.add_argument("job_name")
    p = sub.add_parser("supervise")
    p.add_argument("--executable", required=True)
    for field in ("source-id", "case-id", "publisher-id"):
        p.add_argument("--cloud-" + field)
    p = sub.add_parser("lock-run")
    p.add_argument("--lock", required=True)
    p.add_argument("args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    cloud_binding = None
    if args.command in ("recent-context-maintain", "supervise"):
        fields = (args.cloud_source_id, args.cloud_case_id, args.cloud_publisher_id)
        if any(v is not None for v in fields):
            if any(v is None for v in fields):
                parser.error("all three fixed cloud binding fields are required")
            from .cloud_context import CloudBinding
            cloud_binding = CloudBinding(*fields)
    if args.command == "recent-context-maintain":
        from .context_runtime import recent_context_maintain
        print(json.dumps(recent_context_maintain(args.base, cloud_binding=cloud_binding), ensure_ascii=False))
        return 0
    if args.command == "attachment-capabilities":
        from .attachment_runtime import capabilities
        print(json.dumps(capabilities(args.base)))
        return 0
    if args.command == "lock-run":
        with file_lock(args.lock, nonblocking=True) as acquired:
            if not acquired:
                print(json.dumps({"decision": "silent", "reason": "another hook instance is running", "payload": {}}))
                return 0
            command = args.args[1:] if args.args[:1] == ["--"] else args.args
            return subprocess.call(command, env=dict(os.environ, WECHAT_HOOK_LOCKED="1"))
    if args.command == "supervise":
        print(json.dumps(supervise(args.base, args.executable, cloud_binding=cloud_binding)))
        return 0
    if args.command in ("dead-letter-status", "dead-letter-reconcile"):
        try:
            if args.command == "dead-letter-status":
                result = delivery_failures.status(args.base, args.file)
            else:
                result = delivery_failures.reconcile(
                    args.base, args.file, args.sha256, args.decision, time.time())
        except OSError:
            raise ValueError("dead_letter_storage_unavailable") from None
        except (UnicodeError, json.JSONDecodeError):
            raise ValueError("invalid_dead_letter_journal") from None
        print(json.dumps(result, ensure_ascii=False))
        return 0
    state = WorkerState(args.base, args.state_dir)
    if args.command == "attachment-call":
        try:
            fd = os.open(args.request_file, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 65536:
                    raise ValueError("invalid_request")
                raw = os.read(fd, 65537)
            finally:
                os.close(fd)
            if len(raw) > 65536:
                raise ValueError("invalid_request")
            def unique(pairs):
                value = {}
                for key, item in pairs:
                    if key in value:
                        raise ValueError("invalid_request")
                    value[key] = item
                return value
            request = json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                                 parse_constant=lambda value: (_ for _ in ()).throw(ValueError("invalid_request")))
        except (OSError, ValueError, UnicodeError):
            print(json.dumps({"schema_version": 1, "action": None, "ok": False,
                "result": None, "error": {"code": "invalid_request", "retryable": False,
                                           "refresh_required": False}}))
            return 0
        result = state.attachment_call(args.ids, args.lease, request)
    elif args.command == "claim":
        result = state.claim(args.ids, args.lease)
    elif args.command == "adopt":
        result = state.adopt(args.ids, args.lease)
    elif args.command in ("begin", "refresh", "release"):
        result = getattr(state, args.command)(args.lease)
    elif args.command == "reply":
        reply_text = Path(args.text_file).read_text() if args.text_file else (args.text or "")
        result = state.reply(args.ids, reply_text, args.lease, args.media_path)
    elif args.command == "complete":
        result = state.complete(args.ids, args.lease)
    elif args.command == "enqueue-reply":
        result = state.enqueue_reply(args.ids, args.to, args.context,
                                     Path(args.text_file).read_text() if args.text_file else "",
                                     args.lease, args.media_path)
    elif args.command == "plan":
        result = state.plan(not args.serve_down)
    elif args.command == "notice-result":
        state.notice_result(args.keys, args.accepted)
        result = {"runtime_attempt_recorded": True, "delivery_confirmed": False}
    elif args.command == "recover-prepared":
        result = state.recover_prepared(args.job_name)
    else:
        result = state.prune_seen()
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
