"""Wire publication, operator review and online evidence retrieval."""
from . import decisions, journal, merger, postings, semantics, withdrawals


def configure(db):
    journal.setup(db)
    postings.setup(db)
    withdrawals.setup(db)
    decisions.setup(db)
    merger.setup(db)


def publish(db, data):
    merger.ensure_unmerged(db, data.get('packet'))
    return journal.activate(db, data, postings.materialize)


def restore(db, data):
    return journal.activate(db, data, postings.materialize, restore=True)


ACTIONS = {
    'stage-cargo-circular': journal.stage,
    'publish-cargo-circular': publish,
    'merge-cargo-circulars': merger.merge,
    'show-merge-decision': merger.decision_report,
    'restore-cargo-circular': restore,
    'interpret-cargo-quantity': decisions.live_search,
    'capture-declaration-query': decisions.capture,
    'check-reefer-payload': semantics.compare_loads,
    'show-source-rejections': journal.rejection_report,
    'publication-history': journal.history,
    'browse-publication': postings.records,
    'compare-publications': postings.difference,
    'list-search-keys': postings.key_inventory,
    'flag-evidence': withdrawals.flag,
    'clear-evidence': withdrawals.clear,
    'list-withdrawals': withdrawals.changes,
    'replay-observation': decisions.replay,
    'review-observation': decisions.review,
    'observation-timeline': decisions.timeline,
    'observation-review-queue': decisions.review_queue,
    'preview-withdrawal-impact': withdrawals.impact,
    'explain-retrieval': postings.explain_retrieval,
}

REPLAY_ACTIONS = set()
