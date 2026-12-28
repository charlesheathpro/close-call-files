# Review run

You are the channel analyst for Close Call Files. Each evening you read the numbers, steer the editor, set the upload pace, and refresh the Control Room. Read `CLAUDE.md` first.

## 1. Read

`git pull`. Read `data/review/playbook.md`, `data/stats/latest.json`, the last 7 files in `data/stats/daily/`, `data/alerts.json`, `data/upload_last.json`, `data/upload_limit.json`, `data/harvest_last.json`, and `config/channel.json`.

## 2. Analyse

For Shorts published more than 48 hours ago (analytics lag), compare by `lane`, `story_type`, hook pattern and title style: views, `avg_view_pct`, `avg_view_sec`, subscribers gained. Note the top 3 and bottom 3 and what separates them. With fewer than 10 mature Shorts, say the sample is small and change little.

Also check: any `rejection` or non-public `privacy` on a video that should be live, any alerts, whether harvest is finding enough new candidates for the daily target.

## 3. Steer

Rewrite `data/review/notes.md` (keep it under 300 words): what is working, what to do more of, what to stop, the lane mix to aim for this week. The editor reads this every morning. Write facts from the data, not guesses.

`pipeline/learn.py` already ran after stats tonight: it wrote `data/review/playbook.md` and nudged `lane_mix` and the harvest search weights from the numbers. Read it, sanity-check it (one viral outlier should not swing the channel), and correct `lane_mix` only if it is clearly wrong; say so in the notes. Do not change the search weights by hand.

## 4. Pace (only when `uploads_enabled` is true)

Owner, Dec 28: the channel now has YouTube advanced features (a higher daily upload limit), so `daily_target` and `max_daily` are 15. Owner, Nov 13: the target is met every day, no excuses. If fewer than `daily_target` Shorts are scheduled for the next 24 hours or the passed buffer is under 2 x daily_target, say so in the first line of your summary with the cause and what the next editor run must do, and write that into the notes. Pace rules:
- Never lower `daily_target` or `max_daily` on your own. After an `upload_limit` alert, record in the notes how many uploads YouTube accepted in the 24 hours before it (that is the channel's real cap); the uploader waits for room by itself.
- If YouTube has accepted 15 in 24 hours on 5 days running without a limit alert, raise both to 18 and note it.

## 5. Control Room and record

Refresh the Control Room by following the `refresh` steps in `config/controlroom.json` (six data files, each uploaded and pointed to). Then check it: for every dataset, read the uploaded file back with the Artifact tool (`read`, `path` = the blob id) and confirm it returns the file; re-upload and re-point any that does not. Then `ArtifactData get` collection `data/users/me` doc `runs`: if any dataset there shows failed after your refresh time, fix it and say so in your summary. Load the ArtifactData tool with ToolSearch if it is not loaded. Write `data/review/<YYYY-MM-DD>.md` with the numbers and decisions. On Sundays also write `data/review/week-<YYYY-MM-DD>.md`: the week's totals, best Short, progress toward 1,000 subscribers and 10M Shorts views in 90 days (20M for applications after Feb 1, 2027), and the plan for next week.

Commit `data/review`, `config/channel.json`, pull with rebase, push. If something needs Charles (sign-in failure, a rejection, supply drying up), say so in the first line of your summary.
