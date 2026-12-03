"""Command routing shared by the CLI, demo and integrations."""
from . import disposal, intake, orders, repairs, reports, transfers
from .store import require


COMMANDS = {fn.__name__: fn for fn in (
    intake.station, intake.source, intake.receive, intake.locate, intake.inspect, intake.split,
    intake.incident, intake.review, intake.resolve_recall,
    orders.order, orders.reserve, orders.confirm, orders.cancel, orders.issue,
    orders.approve_substitute, orders.return_items, orders.close,
    repairs.begin_repair, repairs.install, repairs.correct_installation, repairs.finish_repair,
    repairs.warranty, repairs.correct_warranty,
    transfers.transfer, transfers.load, transfers.dispatch, transfers.withdraw_acceptance,
    transfers.sign, transfers.difference, transfers.resolve_difference, transfers.cancel_transfer,
    disposal.handover, disposal.receipt,
)}
# Vocabulary aliases for the disposal workflow; all route to the same handlers
# and share the same journal, reservations and validation.
COMMANDS.update({
    'disposal': disposal.handover,
    'dispose': disposal.handover,
    'scrap': disposal.handover,
    'scrap_machine': disposal.handover,
    'create_disposal': disposal.handover,
    'disposal_handover': disposal.handover,
    'register_handover': disposal.handover,
    'handover_create': disposal.handover,
    'disposal_receipt': disposal.receipt,
    'destroy_receipt': disposal.receipt,
    'destruction_receipt': disposal.receipt,
    'record_receipt': disposal.receipt,
    'scrap_receipt': disposal.receipt,
    'write_off_receipt': disposal.receipt,
})
QUERIES = {fn.__name__: fn for fn in (orders.available, repairs.responsibility, reports.inventory,
                                    reports.work_status, reports.transfer_status, reports.shift,
                                    reports.trace, disposal.handover_status, disposal.disposals)}
QUERIES.update({
    'disposal_status': disposal.handover_status,
    'disposal_record': disposal.handover_status,
    'disposal_detail': disposal.handover_status,
    'disposal': disposal.handover_status,
    'handover': disposal.handover_status,
    'handovers': disposal.disposals,
    'disposal_list': disposal.disposals,
})


def command(store, action, request, arguments):
    require(action in COMMANDS, 'unknown command')
    require(isinstance(arguments, dict), 'arguments must be an object')
    return store.execute(action, request, arguments, COMMANDS[action])


def query(store, action, arguments, known=None):
    require(action in QUERIES, 'unknown query')
    require(isinstance(arguments, dict), 'arguments must be an object')
    return QUERIES[action](store.view(known), **arguments)
