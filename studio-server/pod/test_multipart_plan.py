"""Offline checks for the timed multi-part builder (pod/multipart_plan.py). Run: python -m pytest studio-server/pod"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import multipart_plan as m

PROMPT = (
    "35-second vertical video, fixed front camera, NO PEOPLE anywhere.\nA wrecked house restores itself.\n"
    "0-5s: wrecked house, trash everywhere.\n5-10s: all trash disappears. Nothing else changes.\n"
    "10-15s: new dark grey shingle roof.\n15-20s: siding painted warm white with black trim.\n"
    "20-25s: driveway becomes clean poured concrete directly. No grass on the driveway ever.\n"
    "25-30s: lawn turns green, flowers ONLY in the beds.\n30-35s: drone shot: camera rises and pulls back.\n"
    "Photorealistic, natural daylight."
)


def test_each_clip_gets_only_its_own_segment():
    plan = m.build_plan(PROMPT, 7)
    assert plan and plan["source"] == "timed"
    assert plan["stage_of_clip"] == ["0-5", "5-10", "10-15", "15-20", "20-25", "25-30", "30-35"]
    roof = plan["clip_prompts"][2]
    assert "THIS PART (10-15 s)" in roof and "new dark grey shingle roof" in roof.split("NOT YET")[0].split("ALREADY DONE")[0]
    assert "NOT YET" in roof and "drone" in roof.split("NOT YET")[1]
    assert "ALREADY DONE" in roof and "trash disappears" in roof
    assert "every clip repeats the whole prompt" not in roof


def test_start_state_and_no_people_and_drone():
    plan = m.build_plan(PROMPT, 7)
    assert "STARTING STATE" in plan["clip_prompts"][0] and "ALREADY DONE" not in plan["clip_prompts"][0]
    assert all("No people" in c for c in plan["clip_prompts"])
    assert "people" in plan["wan_negative_extra"] and "grass on driveway" in plan["wan_negative_extra"]
    last = plan["clip_prompts"][6]
    assert "FINAL SHOT" in last and "rises up and pulls back" in last and "NOT YET" not in last
    assert plan["n_final"] == 1 and plan["soft_end"]
    assert "Photorealistic, natural daylight" in plan["clip_prompts"][6]  # trailing note is global, not a stage
    assert "wrecked house" in plan["image_prompt"] and "drone" not in plan["image_prompt"].lower()


def test_untimed_prompts_fall_back():
    assert m.build_plan("a cat on a sofa", 7) is None
    assert m.parse_timed_segments("no stages here")[1] == []


def test_long_prompt_is_squeezed_but_keeps_the_drone_ending():
    plan = m.build_plan(PROMPT, 6)
    assert plan["stage_of_clip"][-1] == "30-35" and plan["n_final"] == 1
