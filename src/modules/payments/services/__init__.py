# The payments module's services:
#   catalog.py            what we sell (plans, domain prices, provider products) -- pure, off the constants
#   checkouts.py          starting a purchase: a checkout at the provider, recorded as an event, our ids attached;
#                         which provider a user pays through; changing a running plan
#   purchases.py          saving a purchase's row, whichever provider it went through
#   polar_purchases.py    our rows kept in step with Polar: its webhooks, refreshing a row, catching up what they miss
#   subscriptions.py      a purchase we have: its terms and payments, ending it now, refunding it, an admin's plans
#   access.py             what a user may do with a project, derived from what's been bought
#   polar.py              the provider's API (Polar, live and sandbox)
