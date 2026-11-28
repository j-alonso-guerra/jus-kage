"""El arnés de evaluación: dónde viven los casos."""

from __future__ import annotations

import pytest

from core.config import Layout
from evals import run as evals

from .conftest import write


def test_cases_live_inside_their_profile(layout: Layout) -> None:
    """Los PRs de una empresa se quedan en la carpeta de esa empresa."""
    acme_case = layout.profile_dir("acme") / "evals" / "api-7"
    write(acme_case / "caso.yaml", "profile: acme\nrepo: acme-inc/api\nnumber: 7\n")
    write(layout.profile_dir("globex") / "evals" / "web-3" / "caso.yaml", "profile: globex\n")
    assert evals.cases_dir(layout, "acme") == layout.profile_dir("acme") / "evals"
    assert [path.name for path in evals.find_cases(layout, None, [])] == ["api-7", "web-3"]
    assert evals.find_cases(layout, "acme", []) == [acme_case]
    assert evals.find_cases(layout, "acme", ["otro"]) == []
    assert evals.find_cases(layout, None, ["web-3"])[0].parent.parent.name == "globex"


@pytest.mark.parametrize("reference", ["api#7", "acme-inc/api", "acme-inc/api#x", "#7", ""])
def test_invalid_references(reference: str) -> None:
    with pytest.raises(SystemExit):
        evals._parse_reference(reference)


def test_reference_and_contamination_check() -> None:
    assert evals._parse_reference("acme-inc/api#7") == ("acme-inc/api", 7)
    assert evals._PEEKS.search("gh pr view 7 -R acme-inc/api --comments")
    assert evals._PEEKS.search("gh api repos/acme-inc/api/pulls/7/comments --paginate")
    assert evals._PEEKS.search("gh pr view 7 --json title,reviews")
    assert not evals._PEEKS.search("gh pr diff 7 -R acme-inc/api")
    assert not evals._PEEKS.search("gh pr view 7 -R acme-inc/api --json title,body,files")
