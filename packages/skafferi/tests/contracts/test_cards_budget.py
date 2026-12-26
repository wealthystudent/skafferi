# SPDX-License-Identifier: Apache-2.0

"""Contract test: skafferi.cards HTML/CSS <= 400 non-blank, non-comment LOC & zero <script>."""

from pathlib import Path

_CARDS_DIR = Path(__file__).resolve().parents[2] / "src" / "skafferi" / "cards"
_HTML_RENDER_FILES = (_CARDS_DIR / "html.py",)


def _count_non_blank_non_comment_lines(path: Path) -> int:
    count = 0
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        count += 1
    return count


def test_cards_html_budget_and_no_script() -> None:
    total_loc = 0
    for path in _HTML_RENDER_FILES:
        assert path.exists(), f"Missing card HTML renderer: {path}"
        text = path.read_text(encoding="utf-8")
        assert "<script" not in text.casefold(), f"Forbidden <script in {path}"
        assert "<form" not in text.casefold(), f"Forbidden <form in {path}"
        total_loc += _count_non_blank_non_comment_lines(path)
    assert total_loc <= 400, f"skafferi/cards HTML/CSS LOC {total_loc} exceeds budget of 400"
