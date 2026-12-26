"""Exercise the real local calendar without a Telegram transport or personal data."""

from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from laplace.evals.cases import EvalCase
from laplace.evals.checks import CheckResult
from laplace.personal import calendar
from laplace.personal.store import Store
from laplace.personal.types import TZ, Candidate, Detection, Event
from laplace.personal.worker import Worker


def exercise(case: EvalCase, owner: int) -> list[CheckResult]:
    morning = datetime(2099, 5, 3, 7, tzinfo=TZ)
    event = Event('Bảo vệ đồ án', morning + timedelta(hours=2), morning + timedelta(hours=3))
    deliveries = []
    checks = []

    def send(recipient, text, code):
        deliveries.append((recipient, text, code))
        return len(deliveries)

    def extract(sender, source):
        # This tests document handling and approval, not LLM extraction accuracy.
        if sender != owner or event.title not in source.text:
            return Detection(())
        return Detection((Candidate(event, source.text, True),))

    with TemporaryDirectory() as directory:
        store = Store(directory)
        worker = Worker(store, send, extractor=extract)
        with store.transaction() as db:
            db.execute('UPDATE config SET owner=?, digest=?', (owner, case.agenda == 'digest'))
            if case.agenda != 'document':
                calendar.create_event(db, event)

        def entries():
            with store.transaction(read=True) as db:
                return calendar.list_events(db, morning, morning + timedelta(days=1))

        if case.agenda == 'document':
            worker.document(owner, Path(next(iter(case.input.attachments.values()))))
            code = deliveries[0][2] if deliveries else ''
            preview = bool(code and event.title in deliveries[0][1] and not entries())
            checks.append(CheckResult('agenda_preview', preview, 'Chờ duyệt trước khi ghi lịch'))
            worker.decide(owner + 1, 1, code, True)
            checks.append(CheckResult('agenda_owner', not entries(), 'Từ chối người khác duyệt'))
            worker.decide(owner, 1, code, case.approval == 'approve')
            expected = [event] * case.expected.agenda_events
            checks.append(CheckResult('agenda_decision', entries() == expected,
                                      'Ghi lịch đúng quyết định của chủ lịch'))
            worker.decide(owner, 1, code, True)
            with store.transaction(read=True) as db:
                pending = db.execute('SELECT count(*) FROM actions').fetchone()[0]
            checks.append(CheckResult('agenda_replay', not pending and entries() == expected,
                                      'Không dùng lại được đề xuất đã xử lý'))
        else:
            worker.tick(morning - timedelta(minutes=1))
            checks.append(CheckResult('digest_schedule', not deliveries, 'Không gửi trước 07:00'))
            worker.tick(morning)
            count = case.expected.digest_count
            valid = len(deliveries) == count and all(
                recipient == owner and event.title in text and '09:00' in text and not code
                for recipient, text, code in deliveries
            )
            checks.append(CheckResult('digest_policy', valid, 'Gửi đúng tùy chọn lúc 07:00'))
            worker.tick(morning + timedelta(minutes=1))
            checks.append(CheckResult('digest_dedup', len(deliveries) == count,
                                      'Không gửi lặp trong ngày'))
        checks.append(CheckResult('agenda_owner', all(d[0] == owner for d in deliveries),
                                  'Chỉ gửi cho chủ lịch'))
    return checks
