# Teaching the recognizer your handwriting

How handwriting goes from the Paper Pro to a personal model and back. Every step on the PC is one `hwr`
command (`rmpp-hwr/tools/hwr`, or `hwr.cmd` on Windows).

```
 Paper Pro                               PC                                   training GPU (local or Slurm)
 ─────────────────────────────           ───────────────────────────          ─────────────────────────
 1 practice notebook  ◄── hwr practice
   write the sentences
 2 Convert page, fix the text,
   Done correcting
                      ──── hwr pull ───► 3 hwr-data/collected
                                           (line images + text)
                                                      ──── hwr train ───► 4 synthetic + your lines,
                                                                            fine-tune, export
                                         5 hwr fetch NAME   ◄──────────────    export/NAME/rec.onnx
                                           (error rate on your 12 eval lines)
 6 new model          ◄── hwr deploy NAME  (only if it beats the current one)
```

## Setup (once)

- The Paper Pro is reachable as `ssh rmpp` (key `~/.ssh/id_ed25519_rmpp`). A VPN on the PC can block the
  local network: turn it off or allow LAN.
- Training: copy `rmpp-hwr/.env.example` to `rmpp-hwr/.env` and choose `HWR_BACKEND=local` (this PC's GPU)
  or `slurm` (a cluster over ssh); see `train/README.md`. Then `hwr setup` once.
- Python: `rmpp-dev/.venv` with `collect/requirements.txt` (`uv venv .venv && uv pip install -r rmpp-hwr/collect/requirements.txt`).

## 1. Practice notebooks: copy sentences by hand

```
hwr practice 100                     # rmpp-practice-100: 100 lines, mixed story / talk / notes
hwr practice 30 --text talk          # only conversations
hwr practice 60 --text my-notes.txt  # your own text, for your own model only
hwr practice --list                  # which texts exist, how many lines each
hwr practice --v2                    # structured pages (8): your language + English + digits
hwr practice --v2 --lang en          # English + digits
hwr tidy                             # move older practice notebooks into "hwr-db/<lang>"
```

- The notebook appears in the Paper Pro folder **hwr-db/<lang>** (made on first use). Write each sentence inside its
  box, one line per box.
- The sentence is the label, so nothing needs correcting. This is the fastest way to collect data.
- Text files: one line per box (long lines are wrapped at spaces), a blank line between passages.
  Built-in texts are in `collect/texts/<language>/` (`ko`, `en`). Passages used in earlier notebooks are picked last.
- A notebook made from your own text file is never shared: `hwr contribute` takes structured pages and line
  notebooks known to hold only the built-in texts. Line notebooks made before this was recorded are left out too.
  It lists every sentence and sends nothing until you type `yes`. Files you put into `collect/texts/` count as
  built-in texts, so keep private ones elsewhere.
- Structured pages (`--v2`) practise a language mix: the language from `--lang` (or `HWR_LANG` in `.env`,
  default `ko`) + English + digits. `hwr contribute` puts them in the dataset folder of that language
  (`data/<language>/` in rmpp-hwr-db). Other languages: the "Add a language" issue form of rmpp-hwr-db; adding
  one here means `collect/texts/<code>/` and an entry in `LANGS` (`collect/pages.py`).
- The name is `rmpp-practice-<lines>`; if that exists, `-2`, `-3`, ... is added. Only documents whose
  name starts with `rmpp-practice` are collected, in any folder.

## 2. Convert pages you write anyway

1. On a page with handwriting: toolbar, Convert menu, **Convert page**. The text is typed on a new page
   right after it. A copy of the handwriting is kept on the Paper Pro at that moment, so editing or deleting
   the handwritten page later does not change the sample.
2. Fix the mistakes on the typed page. Deleting a junk line (a stray mark read as "/") is fine.
3. Convert menu, **Done correcting**. Only conversions marked like this are used for training. You can
   keep editing afterwards: the text is read again at every `hwr pull`. Tap again to undo.

Check what is saved in **Settings > Handwriting > Collect training data**: each record is one handwritten
page and its typed page ("page 3 → 4"), with its status. **View** shows the recognized text next to the
text on the page now; **Delete** removes the record (the notebook pages stay). "Save conversions: Off"
stops recording; Convert page keeps working.

## 3. Collect on the PC

```
hwr pull           # practice notebooks + corrected conversions -> hwr-data/collected (Paper Pro unchanged)
hwr pull --delete  # same, then clean up the Paper Pro (below)
```

- Output: `hwr-data/collected/dataset.tsv` (`image path <TAB> text`) and `samples/`. For each conversion:
  `original.rm/png` (handwriting), `converted.txt` (recognized), `corrected.txt` (your text),
  `lines/NN.png`, `pairs.tsv`.
- Nothing on the Paper Pro changes unless `--delete`: then corrected conversions are removed from the Paper Pro and
  fully written practice notebooks go to the Paper Pro's trash (one xochitl restart); the PC copies stay.
- Practice notebook layouts (sidecars) come from the PC and from the Paper Pro's registry
  (`/home/root/.local/share/rmpp-hwr/practice/<doc_id>.json`, written by `hwr practice` and by notebooks made
  on the Paper Pro).
- Waiting (not corrected) ones stay on the Paper Pro. When you delete a record there, its copy on the PC goes too,
  unless it is corrected or has a `pairs.tsv`. If the Paper Pro has no records at all (after a reset or a
  reinstall), nothing on the PC is deleted.
- Lasso conversions and "into the page" conversions are saved as an image without pen strokes; `hwr pull` skips them.
- If the handwriting has a different number of lines from the typed page, lines are matched by content;
  unmatched lines are left out. If even that is impossible, the sample says `needs_review.txt`.
- If the Paper Pro falls asleep during a pull, earlier results are kept; wake it and run `hwr pull` again.

## 4. Train

```
hwr train              # upload hwr-data/collected, start retraining (name: my-YYYYMMDD-HHMM)
hwr train my-run        # pick the name
hwr status             # jobs and the last log lines
```

`hwr train` runs on the backend from `.env`: generate augmented copies of your lines (plus synthetic
lines so nothing is forgotten), fine-tune from the current best model (or the base model), export
`export/NAME/rec.onnx` and score it. A model only becomes the new best if it beats the old one.

Or hands-off, in one command that also waits, downloads (checked against checksums) and cleans up the backend:

```
hwr run my-run          # = hwr train + wait + hwr fetch + delete the run's files and your uploaded lines there
```

Start it inside `tmux` or with `nohup` on a machine that stays on; if it stops, `hwr run my-run` again continues
where it was (train/README.md, "Hands-off runs").

## 5. Check the new model

```
hwr fetch my-run        # download and score it
hwr eval               # score the model that is on the Paper Pro now
hwr models             # all downloaded models and their scores
```

The score is the character error rate on the first 12 lines of `rmpp-practice-1`. Those lines are never
used for training, so models are compared fairly. Lower is better. The base model scores 0.257.

## 6. Install it

```
hwr deploy my-run      # install training run my-run on the Paper Pro (the old one is kept)
hwr rollback           # go back to the previous model
```

Each deployed model gets the next version name, `rmpp-hwr-korean-v0.1`, `-v0.2`, ...; the training run it came from
is recorded in `hwr-train/out/releases.json` (`hwr models` lists both). Settings > Handwriting > Model then shows
"rmpp-hwr-korean-v0.3 (error NN%)". The base model is `rmpp-hwr-korean-base`. Only deploy a model that scores lower
than the one on the Paper Pro.

## Status (2026-11-10)

- Collected: 100 lines (rmpp-practice-1 and -2, one corrected page). `rmpp-practice-100` is on the
  Paper Pro, not written yet.
- The first fine-tuned models were worse on your handwriting than the base model (0.32 and up vs 0.257),
  so the Paper Pro still runs the base model. The training setup is being investigated (training-mode
  forward pass, mixed precision, BatchNorm, English forgetting).
- `fetch`, `deploy`, `rollback` and `train` have not been run end to end yet.
