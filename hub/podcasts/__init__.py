"""Podcasts on the Hub (docs/podcasts.md): the feeds of the subscriptions, fetched here with every device off.

- feed.py: a feed's XML into the episodes the devices show, and the ids they all agree on
- net.py: fetching it, from the public web only
- client.py: the Hub's requests, over the socket that is this service's alone (access.OwnUser)
- fetcher.py: the service, `python3 -m hub podcasts`
"""
