import threading

orders_statuses = {}
orders_lock = threading.Lock()

subscriptions: list[str] = []
subs_lock = threading.Lock()
