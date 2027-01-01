"""A database router that moves sqlery's tables."""


class Router:
    def db_for_read(self, model, **hints):
        return "jobs" if model._meta.app_label == "sqlery" else None

    db_for_write = db_for_read
