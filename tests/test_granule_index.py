import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "pipeline"))

import granule_index  # noqa: E402
from granule_index import PROVISIONAL, VALIDATED, add, frame_summary, prune  # noqa: E402

RSLC = "NISAR_L1_PR_RSLC_{cy}_034_A_019_4005_DHDH_A_{t}_{t}_P{crid}_N_{cov}_J_{ctr}"
GUNW = "NISAR_L2_PR_GUNW_032_034_A_019_{cy}_4005_HH_20261002T130823_20261002T130857_{t}_{t}_P05023_N_F_J_001"


def rslc(cy, t, crid="05023", cov="F", ctr="001"):
    return RSLC.format(cy=cy, t=t, crid=crid, cov=cov, ctr=ctr)


def test_reprocessed_and_partial_rslc_collapse_per_cycle():
    index = {}
    add(index, rslc("033", "20261014T130823", ctr="001"))
    add(index, rslc("033", "20261014T130823", ctr="002"))  # reprocessed: wins
    add(index, rslc("033", "20261014T130900", cov="P", ctr="009"))  # partial: never beats full
    assert index["034_A_019"][VALIDATED]["RSLC"] == {"33": rslc("033", "20261014T130823", ctr="002")}


def test_pair_product_belongs_to_secondary_cycle():
    index = {}
    add(index, GUNW.format(cy="033", t="20261014T130823"))
    assert index["034_A_019"][VALIDATED]["GUNW"] == {"33": "20261014"}


def test_urgent_and_unparseable_names_ignored():
    index = {}
    add(index, rslc("033", "20261014T130823").replace("_PR_", "_UR_"))
    add(index, "NISAR_ANC_SOMETHING")
    assert index == {}


def test_prune_keeps_rslc_history():
    old = {"RSLC": {"1": rslc("001", "20251101T130823")}, "GCOV": {"1": "20251101", "33": "20261014"}}
    index = {"034_A_019": {PROVISIONAL: json.loads(json.dumps(old)), VALIDATED: old}}
    prune(index, datetime(2026, 10, 22, tzinfo=timezone.utc))
    for bucket in index["034_A_019"].values():
        assert bucket["GCOV"] == {"33": "20261014"}
        assert "1" in bucket["RSLC"]


def test_frame_summary():
    products = {
        "RSLC": {"32": rslc("032", "20261002T130823"), "33": rslc("033", "20261014T130900", cov="P")},
        "GUNW": {"32": "20261002"},
    }
    s = frame_summary({VALIDATED: products})
    assert s["ref_start"] == "2026-10-02T13:08:23Z"  # latest *full* frame
    assert s["latest_rslc"].endswith("_P_J_001") and "20261014" in s["latest_rslc"]
    assert s["acq"] == "20261014T130900 4005 DHDH P;20261002T130823 4005 DHDH F"
    assert json.loads(s["products"]) == {"GUNW": "20261002"}
    assert s["provisional"] == ""
    assert frame_summary({})["ref_start"] is None


def test_validated_wins_and_provisional_fills_gaps():
    index = {}
    add(index, rslc("032", "20261002T130823", crid="05023"), PROVISIONAL)  # not reprocessed yet
    add(index, rslc("033", "20261014T130823", crid="05023"), PROVISIONAL)
    add(index, rslc("033", "20261014T130900", crid="05036", cov="P"), VALIDATED)  # wins although partial
    add(index, "NISAR_L3_PR_SME2_033_034_A_019_4005_DHDH_A_20261014T130823_20261014T130857_P05023_N_F_J_001", PROVISIONAL)
    s = frame_summary(index["034_A_019"])
    assert s["latest_rslc"] == rslc("033", "20261014T130900", crid="05036", cov="P")
    assert s["acq"].count(";") == 1  # one acquisition per cycle
    assert s["provisional"] == "SME2"


def test_provisional_flag_follows_latest_cycle():
    index = {}
    add(index, rslc("033", "20261014T130823", crid="05023"), PROVISIONAL)  # newest is provisional only
    add(index, rslc("032", "20261002T130823", crid="05036"), VALIDATED)
    assert frame_summary(index["034_A_019"])["provisional"] == "RSLC"


def test_format_1_cache_upgrades_to_provisional(tmp_path, monkeypatch):
    path = tmp_path / "granule_index.json"
    path.write_text(json.dumps({"updated_through": "2026-10-29T17:59:46+00:00",
                                "frames": {"034_A_019": {"RSLC": {"33": rslc("033", "20261014T130823")}}}}))
    monkeypatch.setattr(granule_index, "CACHE", path)
    cache = granule_index.load_cache()
    assert cache["frames"]["034_A_019"] == {PROVISIONAL: {"RSLC": {"33": rslc("033", "20261014T130823")}}}
    marks = cache["collections"]
    assert marks["C2853145197-ASF"] == "2026-10-29T17:59:46+00:00"  # provisional RSLC: incremental
    assert "C3622236985-ASF" not in marks  # validated RSLC: backfilled on the next run
