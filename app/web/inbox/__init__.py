"""The Inbox (#18, extended by #19): every exception kind waiting on the owner.

queue.py builds the waiting list and the pinned token row; panes.py holds one
view model per item kind; routes.py serves the queue page, the deep links, and
the row actions; keys.py holds the deep-link key grammar the notifier and the
worker share.
"""