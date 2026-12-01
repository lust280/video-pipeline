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
    assert "Later stages" in roof and "drone" in roof.split("Later stages")[1]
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


def test_clip1_is_static_wreck_without_later_stage_leak():
    plan = m.build_plan(PROMPT, 7)
    c0 = plan["clip_prompts"][0]
    assert "STARTING STATE" in c0 and "wrecked house" in c0
    assert "Locked tripod" in c0 and "no push-in" in c0
    assert "restores itself" not in c0
    assert "rises up" not in c0 and "aerial view of the finished" not in c0
    assert "poured concrete" not in c0 and "NOT YET, do not show:" not in c0
    assert "drone" not in c0.lower() or "no drone" in c0.lower()
    negs = plan["clip_negatives"]
    assert len(negs) == 7
    assert "drone" in negs[0] and "aerial" in negs[0] and "finished house" in negs[0]
    assert all("drone" in n and "aerial" in n for n in negs[:-1])
    assert "drone" not in (negs[6] or "") and "aerial" not in (negs[6] or "")


def test_middle_clips_do_not_spell_out_the_drone_move():
    plan = m.build_plan(PROMPT, 7)
    roof = plan["clip_prompts"][2]
    assert "new dark grey shingle roof" in roof
    assert "rises up and pulls back" not in roof
    assert "aerial view of the finished" not in roof
    assert "restores itself" not in roof
    assert "Start state (still true" not in roof
