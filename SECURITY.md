# Security

## Reporting a vulnerability

Please don't open a public issue for a security problem, such as a way to leak API keys or to place orders without permission. Report it through the [private advisory form](https://github.com/Salmon46/GammaTrade-Public-Release/security/advisories/new) instead. You will get an answer within a week.

## Supported versions

Fixes go into the latest release only.

| Version | Supported |
| --- | --- |
| 1.0.x | Yes |

## Protecting your account

- Give API keys permission to trade, but never to withdraw. If the venue allows it, also restrict them to your IP address.
- Keep keys in `.env` or in environment variables. The repository's `.gitignore` excludes `.env`.
- A strategy is a Python program that can do anything you can. Read one before you run it, and the same goes for compiled libraries.
- Don't make the Redis port of the Docker services reachable from other machines, since whoever can write to it can place orders. The compose file binds every port to `127.0.0.1`.
- Before trading real money, run the strategy on the venue's paper account first, set `max_daily_loss` and `max_drawdown`, and consider `require_verified = true` in `gammatrade.toml`.
