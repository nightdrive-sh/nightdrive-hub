# Security

The Hub keeps a person's files (tasks, notes, recordings) and every version of them, and decides who gets in, so a
security problem in it matters. Thank you for reporting one.

## Supported versions

| Version                                             | Supported                                                   |
| --------------------------------------------------- | ----------------------------------------------------------- |
| The latest release (`main` until the first release) | Yes                                                         |
| Older releases                                      | No: update the checkout and run `./install-server.sh` again |

Fixes are made in `main` and released as soon as they are ready, sooner if the problem is serious.

## Reporting a vulnerability

Please don't open a public issue or discussion for a vulnerability.

- **On GitHub:** this repository's **Security** tab › **Report a vulnerability**. Only the maintainer sees the report.
- **By email**, if you can't use GitHub: security@nightdrive.sh.

Tell what you found, how to reproduce it and what it lets someone do. The commit you run (`git rev-parse HEAD` in
the checkout) helps.

What counts: anyone but the Hub's owner reading, changing or deleting their files or history, getting past the
access check (docs/protocol.md › Access), a request that takes the Hub down or fills its disk past its limits
(protocol.md › Limits), or the installer or the services leaving more open than the README says.

## What happens next

- You get a reply within a week.
- Once the problem is confirmed, it is fixed and released, and you hear when.
- The fix is announced in the release notes, with your name if you'd like.

How soon a fix is released, counted from the confirmation:

| Severity                                                                                            | Fix released        |
| --------------------------------------------------------------------------------------------------- | ------------------- |
| Critical: someone outside the owner's devices reads or changes their files, or runs code on the Hub | Within 7 days       |
| High: the same, but it needs a step of the owner's, or another user of the same machine            | Within 30 days      |
| Medium and low                                                                                      | In the next release |

A one-person project can miss these: if it does, you hear why and when instead.

## The EU's Cyber Resilience Act and NIS2

The Hub is free, open-source software, made and given away without payment, sales, paid support or data collection.
As we understand them, the Cyber Resilience Act (EU 2024/2847) doesn't apply to free software that isn't supplied in
the course of a commercial activity, and NIS2 (EU 2022/2555) concerns organisations in its sectors, not software like
this. The Hub therefore makes no CRA declaration of conformity. It still handles vulnerabilities as above. This is our
reading, not legal advice.
