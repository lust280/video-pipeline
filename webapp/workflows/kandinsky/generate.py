"""Run one native, silent generation per adjacent reference pair."""
import json
from pathlib import Path
import sys
import time

import yaml
from kandinsky import get_pipeline

job = Path(sys.argv[1])
device = sys.argv[2]
config_path = job / "config.yaml"
config = yaml.safe_load(Path(f"kandinsky/configs/devices/{device}.yaml").read_text())
config["checkpoint"] = "pro-distill"
config["beautifier"] = {"name": "none"}
config_path.write_text(yaml.safe_dump(config))
start = time.monotonic()
pipe = get_pipeline(config_path, attention_engine="sdpa" if device != "h100" else None)
print(f"KANDINSKY model_load_seconds={time.monotonic() - start:.1f}", flush=True)
prompts = json.loads((job / "prompts.json").read_text())
for index, prompt in enumerate(prompts):
    print(f"KANDINSKY Generating clip {index+1}/{len(prompts)}", flush=True)
    start = time.monotonic()
    pipe(
        text=prompt,
        image=[[str(job / f"reference-{index}.jpg"), str(job / f"reference-{index+1}.jpg")]],
        sample_audio=True,  # Pro Distill PiFlow requires audio; assembly strips it.
        time_length=5,
        save_path=job / f"clip-{index}.mp4",
        seed=1729 + index,
    )
    print(f"KANDINSKY clip_seconds={time.monotonic() - start:.1f}", flush=True)
