# Putting the tally on a real server

**Not tested here.** These files were written but Docker was not available in the build environment, so run through them
on a spare server well before election day and fix anything that differs on your host.

1. Get a small Linux server (2 CPUs and 4 GB is plenty for the measured load) with a public address and a domain name.
2. `cp deploy/env.example deploy/.env`, fill it in (a long random admin token; the party name; the party's abbreviation as it
   appears on the ballot list).
3. `docker compose -f deploy/docker-compose.yml --env-file deploy/.env up -d --build`. Caddy fetches the HTTPS certificate.
4. Load the data inside the container: `docker compose -f deploy/docker-compose.yml exec tally python manage.py build`,
   then your real station list (`stations`), agents (`agents --roster`) and staff logins (`viewer`).
5. Run `deploy/backup.sh` from cron and keep a copy somewhere else. Test a restore.
6. Before election day: run `tools/loadtest.py` against a COPY on this server, and have several people try the agent page
   from real phones on real mobile data.

Why SQLite is still fine: it handled all 55,974 stations reporting in about three minutes on a small machine. If you want several
application servers, move to PostgreSQL; that is a code change, not a setting.

## Before going live
Run `python deploy/preflight.py --url https://YOUR-ADDRESS` and fix every FAIL. Then follow `docs/FIELD_REHEARSAL.md` with real phones.
