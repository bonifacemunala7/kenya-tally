# Personal data in the tally: a checklist (not legal advice)

The system holds: agents' names and phone numbers, photos of signed forms (which can carry names and signatures), text-message
bodies, and reviewer names. In Kenya this is personal data under the Data Protection Act, 2019. Have a lawyer confirm the points
below for your party, because I am not one and the rules have detail I may have wrong.

- **Registration:** check whether the party must register with the Office of the Data Protection Commissioner as a data controller or processor.
- **Lawful basis and notice:** tell agents what is collected, why, who sees it and for how long, and get their agreement.
- **Minimum:** the evidence pack leaves out phone numbers. Only the people who need phone numbers (coordinators chasing silent stations) should have a login that shows them.
- **Access:** give staff the smallest login that works. A coordinator code sees only their own area. Revoke logins after the election (`UPDATE viewers SET active=0`, or ask for a command to do it).
- **Retention:** decide how long to keep photos and numbers. After the election run `python manage.py wipe-personal <election> --yes` to erase agent names and phone numbers; results, audit hashes and photos stay.
- **Security:** HTTPS only (see deploy/), a long admin token, backups kept off the server and encrypted at rest, token CSV files deleted once handed out.
- **Breaches:** have a plan for who is told and how fast if a token file or database leaks. As I understand the Act, a breach must be reported to the Commissioner within 72 hours; check this.
- **What you may publish and when:** a party tally is not an official result. Ask a lawyer what the party may say publicly on election night.
