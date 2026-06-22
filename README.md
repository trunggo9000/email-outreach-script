# Email Outreach Script

A small Python script for preparing and sending personalized outreach emails.

## Install

```bash
pip install -r requirements.txt
cp info.json.example info.json
cp outreach_targets.example.csv outreach_targets.csv
```

Edit `info.json` with your Gmail address, Gmail app password, profile fields, and resume path.
Edit `outreach_targets.csv` with the companies and contacts you want to email.

`info.json`, resumes, generated logs, and generated CSV outputs are ignored by Git.

## Commands

```bash
python emailer.py preview --limit 10
python emailer.py send --dry-run --limit 5
python emailer.py send --limit 5
python emailer.py status
```

Optional helpers:

```bash
python emailer.py discover --limit 100
python emailer.py linkedin-plan --limit 20
```

Use `email_approved=yes` in `outreach_targets.csv` for rows that are ready to send.
