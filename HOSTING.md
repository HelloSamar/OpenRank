# Hosting the admin quiz bot on a server

The bot has to listen to Telegram all the time. GitHub Actions can host it, but it is not a good home:
it costs a lot of minutes on a private repository, it restarts every ~5.5 hours, and GitHub can delay a
restart. **A small always-on machine is better**: a cheap VPS (about 1 GB of memory is plenty), a spare PC or a
Raspberry Pi. The bot needs no open port and no domain: it only makes outgoing connections to Telegram.

## 1. Put the bot on the server

```
sudo apt install -y git python3 python3-pip        # or: Docker
sudo git clone https://github.com/<you>/<repo>.git /opt/openrank
cd /opt/openrank && pip3 install -r requirements.txt
```

Fill in the settings (`deploy/openrank.env.example` lists them all). The four that matter are `BOT_TOKEN`,
`CHAT_ID`, `OWNER_CHAT_ID` and `SCORES_SALT` (**use the same salt as before**, or everybody starts a new
leaderboard row). Keep the file private: `chmod 600`.

Check everything before going live:

```
set -a; . /etc/openrank.env; set +a
python3 admin_quiz.py --preflight
```

It lists, with a tick or a cross, whether the token works, the bot is in the group and an admin, no webhook or
other program is reading the bot's messages, the quiz files pass, and the settings are valid. Fix every cross.

## 2. Keep it running

**With systemd** (recommended on Linux): copy `deploy/openrank-admin-bot.service` to `/etc/systemd/system/`, edit the
user and paths, then `sudo systemctl enable --now openrank-admin-bot`. It restarts the bot after a crash or a reboot.
Logs: `journalctl -u openrank-admin-bot -f`.

**With Docker:** `docker compose -f deploy/docker-compose.yml up -d --build` (copy the env file first).

## 3. Switch GitHub off

Set the repository variable `ADMIN_BOT_PAUSED` to `true` (and cancel a run in progress) so GitHub and the server
do not both listen. Copy the latest `scores.json`, `stats.json` and `alerts.json` from the repository to the server
folder **before** starting the bot there. From now on the server's copies are the live ones: do not commit them
(the bot only commits when `ADMIN_COMMIT_DATA=1`, which only the GitHub workflow sets).

## 4. Find out when the bot dies (heartbeat)

A bot that has died cannot tell you. Use a free watcher instead:

1. Create a free account at <https://healthchecks.io> (or UptimeRobot "heartbeat" monitor).
2. Make a check with a period of 5 minutes and a grace time of 5 minutes; add your Telegram or e-mail as the way to be told.
3. Put its ping address in `HEARTBEAT_URL`.

The bot pings every minute while it is working, **also while a quiz is running**, and stops pinging if it gets
stuck (silent for 3 minutes). When the pings stop, the watcher tells you. The bot also sends the owner a
"started" message each time it starts, so you notice crash loops.

## 5. Back up, update

* `deploy/backup.sh`: a daily copy of the scores, statistics and quiz files, keeping the last 14.
  Cron: `0 3 * * * /opt/openrank/deploy/backup.sh`. Copy the backups off the server now and then.
* `deploy/update.sh`: pulls new quiz files and code from GitHub (fast-forward only, never touches the data files).
  Cron: `*/10 * * * * /opt/openrank/deploy/update.sh`. Quiz files are read fresh at every `/startOpenRank`, so new
  chapters appear without a restart. After a code update run `sudo systemctl restart openrank-admin-bot` (a running
  quiz finishes posting its results first).

## 6. Test without risking the real group

Create a **second bot** with @BotFather (`/newbot`), a small **test group** with you and one friend, and run the
server (or your own computer) with that bot's token and `CHAT_ID` = the test group's id. Everything can be tried
there: the menu, a short quiz (`ADMIN_COUNTS=5,10`), `/stopOpenRank`, killing the bot in the middle of a quiz to
see it recover the scores, and `--preflight`. With the real bot you can use `--test-chat` and `TEST_CHAT_ID` the same way
(nothing is saved to the leaderboards in test mode). Switch to the real token only when all of it works.
