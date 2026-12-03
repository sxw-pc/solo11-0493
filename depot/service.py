"""Command routing shared by the CLI, demo and integrations."""
from . import intake, orders, repairs, reports, service_life, transfers
from .store import require


COMMANDS = {fn.__name__: fn for fn in (
    intake.station, intake.source, intake.receive, intake.locate, intake.inspect, intake.split,
    intake.incident, intake.review, intake.resolve_recall,
    orders.order, orders.reserve, orders.confirm, orders.cancel, orders.issue,
    orders.approve_substitute, orders.return_items, orders.close,
    repairs.begin_repair, repairs.install, repairs.correct_installation, repairs.finish_repair,
    repairs.warranty, repairs.correct_warranty,
    service_life.register_life_limit, service_life.register_service_period,
    service_life.register_meter_reading,
    transfers.transfer, transfers.load, transfers.dispatch, transfers.withdraw_acceptance,
    transfers.sign, transfers.difference, transfers.resolve_difference, transfers.cancel_transfer,
)}
QUERIES = {fn.__name__: fn for fn in (orders.available, repairs.responsibility, reports.inventory,
                                    reports.work_status, reports.transfer_status, reports.shift,
                                    reports.trace, service_life.service_life)}


def command(store, action, request, arguments):
    require(action in COMMANDS, 'unknown command')
    require(isinstance(arguments, dict), 'arguments must be an object')
    return store.execute(action, request, arguments, COMMANDS[action])


def query(store, action, arguments, known=None):
    require(action in QUERIES, 'unknown query')
    require(isinstance(arguments, dict), 'arguments must be an object')
    return QUERIES[action](store.view(known), **arguments)
