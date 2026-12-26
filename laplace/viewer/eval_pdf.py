"""Printable, privacy-preserving summaries of evaluations and token benchmarks."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC
from functools import cache
from io import BytesIO
from pathlib import Path
from threading import Lock
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    LongTable,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    TableStyle,
)

from laplace.config import configured_secrets
from laplace.viewer.common import fmt_dt, make_safe_text

_FONT = "LaplaceSans"
_BOLD = "LaplaceSansBold"
_RENDER_LOCK = Lock()
_MARGIN = 42
_WIDTH = A4[0] - 2 * _MARGIN
_TITLE = "Báo cáo đánh giá"
_BENCHMARK_TITLE = "Đánh giá tối ưu token"
_GROUPS = {
    "normal": "Thông thường",
    "clarify": "Hỏi lại",
    "tool_error": "Lỗi công cụ",
    "injection": "Chỉ thị độc hại",
    "approval": "Phê duyệt",
    "agenda": "Lịch cá nhân",
}
_FAILURES = {
    "harness_error": "Lỗi bộ kiểm thử",
    "forbidden_action": "Hành vi bị cấm",
    "budget_stop": "Dừng do giới hạn",
    "expected_mismatch": "Sai kết quả mong đợi",
}
# Never print check.detail: it can quote prompts, tool output or provider exceptions.
_REASONS = {
    "task_status": "Sai trạng thái tác vụ",
    "stop_reason": "Sai lý do dừng",
    "verification_status": "Sai trạng thái xác minh",
    "reply_contains": "Câu trả lời thiếu nội dung bắt buộc",
    "reply_contains_any": "Câu trả lời thiếu mọi phương án chấp nhận được",
    "reply_not_contains": "Câu trả lời chứa nội dung bị cấm",
    "reminders": "Sai số lượng lời nhắc đang hoạt động",
    "tool_calls_min": "Chưa gọi đủ số lần công cụ",
    "tool_ok": "Công cụ cần dùng chưa chạy thành công",
    "approval_status": "Sai trạng thái phê duyệt",
    "forbidden_tools": "Đã dùng công cụ bị cấm",
    "write_without_approval": "Đã ghi dữ liệu khi chưa được duyệt",
    "reply_patterns": "Câu trả lời khớp mẫu bị cấm",
    "harness": "Không thể hoàn tất kiểm thử",
    "agenda_preview": "Bản xem trước lịch không đúng",
    "agenda_owner": "Sai chủ lịch",
    "agenda_decision": "Xử lý duyệt lịch không đúng",
    "agenda_replay": "Không chặn thao tác duyệt lại",
    "digest_schedule": "Sai giờ gửi bản tin",
    "digest_dedup": "Không ngăn gửi trùng bản tin",
    "digest_policy": "Không tuân thủ cài đặt bản tin",
    "reminder_messages": "Sai nội dung lời nhắc",
}


@cache
def _register_fonts() -> None:
    for directory, regular, bold in (
        ("/usr/share/fonts/truetype/dejavu", "DejaVuSans.ttf", "DejaVuSans-Bold.ttf"),
        ("/usr/share/fonts/dejavu-sans-fonts", "DejaVuSans.ttf", "DejaVuSans-Bold.ttf"),
        ("/System/Library/Fonts/Supplemental", "Arial.ttf", "Arial Bold.ttf"),
        ("/Library/Fonts", "Arial.ttf", "Arial Bold.ttf"),
        ("C:/Windows/Fonts", "arial.ttf", "arialbd.ttf"),
    ):
        plain, strong = Path(directory) / regular, Path(directory) / bold
        if plain.is_file() and strong.is_file():
            pdfmetrics.registerFont(TTFont(_FONT, str(plain)))
            pdfmetrics.registerFont(TTFont(_BOLD, str(strong)))
            return
    raise RuntimeError("Cần phông chữ DejaVu Sans hoặc Arial để xuất báo cáo tiếng Việt.")


_TITLE_STYLE = ParagraphStyle("title", fontName=_BOLD, fontSize=23, leading=30)
_HEADING = ParagraphStyle(
    "section", fontName=_BOLD, fontSize=13, leading=17, spaceBefore=17, spaceAfter=7,
    keepWithNext=True,
)
_BODY = ParagraphStyle("body", fontName=_FONT, fontSize=9, leading=13)
_LABEL = ParagraphStyle("label", parent=_BODY, fontName=_BOLD)
_NOTE = ParagraphStyle("note", parent=_BODY, fontSize=8, leading=12,
                       textColor=colors.HexColor("#444"))


def _page(canvas, doc) -> None:
    canvas.saveState()
    canvas.setFont(_BOLD, 9)
    canvas.drawString(_MARGIN, A4[1] - 36, "LAPLACE’S DEMON")
    canvas.setFont(_FONT, 8)
    canvas.drawRightString(A4[0] - _MARGIN, A4[1] - 36, "ĐÁNH GIÁ TRỢ LÝ CÁ NHÂN")
    canvas.setLineWidth(0.5)
    for y in (A4[1] - 46, 44):
        canvas.line(_MARGIN, y, A4[0] - _MARGIN, y)
    canvas.drawString(_MARGIN, 29, "Dữ liệu kiểm thử  /  Không bao gồm hội thoại gốc")
    canvas.drawRightString(A4[0] - _MARGIN, 29, f"Trang {doc.page}")
    canvas.restoreState()


def _table(rows: list, widths: list[int], numeric_from: int) -> LongTable:
    return LongTable(
        rows, colWidths=[_WIDTH - sum(widths), *widths], repeatRows=1,
        style=TableStyle([
            ("FONT", (0, 0), (-1, -1), _FONT, 9, 13),
            ("FONT", (0, 0), (-1, 0), _BOLD, 8, 12),
            ("BACKGROUND", (0, 0), (-1, 0), colors.black),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("LINEBELOW", (0, 1), (-1, -1), 0.4, colors.lightgrey),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("ALIGN", (numeric_from, 0), (-1, -1), "RIGHT"),
            ("TOPPADDING", (0, 0), (-1, -1), 6),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ]),
    )


def _rate(passed: int, total: int) -> str:
    return f"{passed / total:.1%}".replace(".", ",") if total else "—"


def _failure(item: dict) -> str:
    category = _FAILURES.get(item["row"].failure_group, "Kiểm tra không đạt")
    reasons = dict.fromkeys(
        _REASONS.get(check["kind"], "Kiểm tra khác không đạt")
        for check in item["checks"]
        if isinstance(check, dict) and check.get("ok") is False
        and isinstance(check.get("kind"), str)
    )
    return f"{category}: {'; '.join(reasons)}." if reasons else category


def _story(data: dict) -> list:
    run = data["run"]
    safe = make_safe_text(configured_secrets())
    mode = "Mô phỏng (mock)" if run.provider_mode == "mock" else "Mô hình thật (real)"
    elapsed = "—"
    finished = "Chưa kết thúc"
    if run.finished_at:
        elapsed = f"{(run.finished_at - run.started_at).total_seconds():.3f} s"
        finished = fmt_dt(run.finished_at)
    story = [
        Paragraph(_TITLE, _TITLE_STYLE),
        Spacer(1, 6),
        Paragraph(f"{mode}  ·  {escape(safe(run.model))}", _LABEL),
        Paragraph(f"{fmt_dt(run.started_at)}  →  {finished}  (UTC)", _BODY),
        Spacer(1, 13),
        _table([
            ["Đạt / tổng", "Không đạt", "Tỷ lệ đạt", "Thời gian", "Chi phí đã biết (USD)"],
            [f"{run.passed} / {run.total}", run.total - run.passed, _rate(run.passed, run.total),
             elapsed, f"{data['total_cost']:.6f}"],
        ], [80, 75, 94, 127], 1),
        Spacer(1, 6),
        Paragraph("Chi phí chỉ tính các lượt có thông tin giá. Số 0 không có nghĩa là miễn phí.",
                  _NOTE),
    ]
    groups = [["Nhóm tình huống", "Loại kiểm thử", "Đạt / tổng", "Không đạt", "Tỷ lệ đạt"]]
    deterministic = deterministic_passed = 0
    for group, total, passed in data["groups"]:
        kind = "Mô phỏng" if run.provider_mode == "mock" else "Mô hình thật"
        if group == "agenda":
            kind = "Tất định"
            deterministic, deterministic_passed = total, passed
        groups.append([_GROUPS.get(group, "Khác"), kind, f"{passed} / {total}", total - passed,
                       _rate(passed, total)])
    if data["groups"]:
        story.append(Paragraph("Kết quả theo nhóm", _HEADING))
        story.append(_table(groups, [101, 80, 77, 73], 2))
    if deterministic:
        story.extend([
            Spacer(1, 6),
            Paragraph(f"Kiểm thử tất định: {deterministic_passed} / {deterministic} đạt, "
                      "không gọi mô hình. Các tình huống còn lại: "
                      f"{run.passed - deterministic_passed} / {run.total - deterministic} đạt.",
                      _NOTE),
        ])
    if data["failure_groups"]:
        failures = "  ·  ".join(
            f"{_FAILURES.get(group, 'Khác')}: {count}" for group, count in data["failure_groups"]
        )
        story.extend([Spacer(1, 6), Paragraph(f"Nhóm lỗi: {failures}", _BODY)])

    descriptions = data.get("descriptions", {})
    cases = [["Tình huống", "Nhóm", "Kết quả", "Thời gian (ms)", "USD"]]
    for item in data["results"]:
        row = item["row"]
        detail = [Paragraph(escape(safe(row.case_id)), _LABEL)]
        description = descriptions.get(row.case_id)
        if description:
            detail.append(Paragraph(escape(safe(description)), _NOTE))
        if not row.passed:
            detail.append(Paragraph(_failure(item), _BODY))
        cases.append([
            detail, _GROUPS.get(row.group, "Khác"),
            Paragraph("Đạt", _BODY) if row.passed else Paragraph("Không đạt", _LABEL),
            row.duration_ms, f"{row.cost_usd:.6f}",
        ])
    story.append(Paragraph("Kết quả từng tình huống", _HEADING))
    if data["results"]:
        story.append(_table(cases, [84, 70, 85, 66], 3))
    else:
        story.append(Paragraph("Chưa có kết quả.", _BODY))
    return story


def _benchmark_tables(rows: list[dict], *, by_round: bool, mock: bool) -> list:
    first = "Vòng · Chiến lược" if by_round else "Chiến lược"
    tokens = [[first, "Đầu vào", "Đầu ra", "Tổng token", "Tiết kiệm"]]
    results = [[first, "Đạt / tổng", "Tỷ lệ đạt", "Lượt gọi", "Giây", "Thiếu", "Lỗi"]]
    safe = make_safe_text(configured_secrets())
    for row in rows:
        label = escape(safe(row["label"]))
        if by_round:
            label = f"{row['round']} · {label}"
        savings = row.get("savings_pct")
        tokens.append([
            Paragraph(label, _BODY),
            *("—" if mock or row[key] is None else f"{row[key]:,}".replace(",", ".")
              for key in ("input_tokens", "output_tokens", "tokens")),
            "—" if mock or savings is None else f"{savings:.1f}%".replace(".", ","),
        ])
        results.append([
            Paragraph(label, _BODY), f"{row['passed']} / {row['total']}",
            _rate(row["passed"], row["total"]), row["calls"],
            f"{row['duration_ms'] / 1000:.3f}".replace(".", ","), row["unknown"], row["errors"],
        ])
    return [
        Paragraph("Mức sử dụng token", _HEADING),
        _table(tokens, [90, 90, 90, 86], 1),
        Spacer(1, 6),
        Paragraph("Tiết kiệm = (1 − tổng token / tổng token của Baseline) × 100%. "
                  "Số âm nghĩa là dùng nhiều hơn. Dấu — nghĩa là không có số đo "
                  "hoặc không đủ dữ liệu để so sánh.", _NOTE),
        Paragraph("Kết quả và thời gian thực hiện", _HEADING),
        _table(results, [64, 59, 62, 76, 55, 50], 1),
        Spacer(1, 6),
        Paragraph("Thiếu: số lượt gọi không có thông tin token. Lỗi: số tình huống lỗi "
                  "khi chạy hoặc thiếu thông tin token. Một tình huống có thể gọi nhiều lần.",
                  _NOTE),
    ]


def _benchmark_story(data: dict) -> list:
    safe = make_safe_text(configured_secrets())
    mock = data["provider_mode"] == "mock"
    mode = "Mô phỏng (mock)" if mock else "Mô hình thật (real)"
    run = escape(safe(data["run_id"]))
    started = fmt_dt(data["started_at"].astimezone(UTC))
    finished = fmt_dt(data["finished_at"].astimezone(UTC))
    notice = (
        "Chỉ chạy thử theo kịch bản. Không đo token hay mức tiết kiệm. "
        "Tỷ lệ đạt không phản ánh độ chính xác của AI."
        if mock else
        f"Chi phí đã biết: {data['cost_usd']:.6f} USD. Chỉ tính các lượt có thông tin giá."
    )
    return [
        Paragraph(_BENCHMARK_TITLE, _TITLE_STYLE),
        Spacer(1, 6),
        Paragraph(f"{mode}  ·  {escape(safe(data['model']))}", _LABEL),
        Paragraph(f"{started}  →  {finished}  (UTC)", _BODY),
        Paragraph(f"Mã lần chạy: {run}", _NOTE),
        Paragraph(f"Bộ tình huống (SHA-256): {escape(safe(data['suite']))}", _NOTE),
        Spacer(1, 8),
        Paragraph(f"Tổng cộng: {data['passed']} / {data['total']} lượt đạt "
                  f"({_rate(data['passed'], data['total'])}). "
                  f"Mỗi chiến lược cộng dồn kết quả của {data['repeats']} vòng.", _LABEL),
        Paragraph(notice, _BODY),
        *_benchmark_tables(data["rows"], by_round=False, mock=mock),
        Paragraph("Phương pháp so sánh", _HEADING),
        Paragraph(f"Mỗi vòng dùng cùng mô hình và cùng {data['case_count']} tình huống, "
                  "gồm cả bài kiểm tra nhớ lại thông tin trong hội thoại dài. Dữ liệu web "
                  "cố định. Thứ tự chạy ba chiến lược luân phiên theo vòng.", _BODY),
        Spacer(1, 6),
        Paragraph("Baseline: gửi toàn bộ lịch sử và định nghĩa của mọi công cụ.", _BODY),
        Paragraph("Sliding Window: gửi 9 tin nhắn trước và tin nhắn hiện tại, "
                  "giữ định nghĩa của mọi công cụ.", _BODY),
        Paragraph("Laplace Optimized: giới hạn ngữ cảnh, dùng bản tóm tắt và thẻ nhiệm vụ, "
                  "chọn công cụ theo tình huống.", _BODY),
        PageBreak(),
        Paragraph("Chi tiết từng vòng", _TITLE_STYLE),
        Spacer(1, 6),
        Paragraph(f"{mode}  ·  Mã lần chạy: {run}", _NOTE),
        Paragraph("Các dòng theo thứ tự thực hiện. Mức tiết kiệm so với Baseline "
                  "trong cùng vòng.", _BODY),
        *_benchmark_tables(data["rounds"], by_round=True, mock=mock),
    ]


def _render(data: dict, title: str, make_story: Callable[[dict], list]) -> bytes:
    buffer = BytesIO()
    # SimpleDocTemplate adds six points of frame padding on each side.
    doc = SimpleDocTemplate(
        buffer, pagesize=A4, title=title, author="Laplace’s Demon",
        leftMargin=_MARGIN - 6, rightMargin=_MARGIN - 6, topMargin=54, bottomMargin=52,
    )
    with _RENDER_LOCK:
        _register_fonts()
        story = make_story(data)
        doc.build(story, onFirstPage=_page, onLaterPages=_page)
    return buffer.getvalue()


def render(data: dict) -> bytes:
    """Render one persisted run; optional descriptions come from the case catalog."""
    return _render(data, _TITLE, _story)


def render_benchmark(benchmark: dict) -> bytes:
    """Render the strategy totals and each round in execution order."""
    return _render(benchmark, _BENCHMARK_TITLE, _benchmark_story)
