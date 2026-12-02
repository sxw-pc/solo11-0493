"""Replay a fictional operating day using the public command service."""
from .service import command, query


def demo(store):
    def run(action, key, **args):
        return command(store, action, f'demo:{key}', args)

    north, south = '松汀站', '云砾站'
    run('station', 'north', id=north)
    run('station', 'south', id=south)
    run('source', 'source', id='DEMO-S1', model='M-17', owner='公用设施周转库')
    for key, component in [('DEMO-A1', 'drive'), ('DEMO-A2', 'drive'), ('DEMO-A3', 'sensor')]:
        run('receive', key, id=key, source='DEMO-S1', batch='DEMO-B1', component=component,
            station=north, location='R1')
        run('inspect', key + ':pass', id=key + '-QC', item=key, outcome='pass', observation='台架正常')
    run('order', 'order', id='DEMO-W1', station=north,
        lines={'drive': dict(model='M-17', component='drive', mode='loan')})
    run('reserve', 'reserve', order='DEMO-W1', assignments={'drive': 'DEMO-A1'})
    run('confirm', 'confirm', order='DEMO-W1')
    run('issue', 'issue', order='DEMO-W1', station=north, lines=['drive'])
    run('transfer', 'transfer', id='DEMO-T1', origin=north, destination=south, items=['DEMO-A2', 'DEMO-A3'])
    run('load', 'load', transfer='DEMO-T1', station=north, items=['DEMO-A2', 'DEMO-A3'])
    run('dispatch', 'dispatch', transfer='DEMO-T1', station=north, items=['DEMO-A2', 'DEMO-A3'])
    run('withdraw_acceptance', 'withdraw', id='DEMO-Q4', transfer='DEMO-T1', station=north,
        item='DEMO-A2', observation='运输前发现检验登记不全')
    run('sign', 'sign', transfer='DEMO-T1', station=south, location='I1', items=['DEMO-A2'])
    run('difference', 'difference', id='DEMO-D1', transfer='DEMO-T1', station=south,
        item='DEMO-A3', observation='第二货箱仍待核对')
    run('incident', 'incident', id='DEMO-C1', batch='DEMO-B1', evidence='台架记录确认编号 A1 有异响',
        targets=['DEMO-A1'])
    run('return_items', 'return', order='DEMO-W1', station=south, location='R2',
        received={'drive': {'disposition': 'repair'}})
    run('close', 'close', order='DEMO-W1')
    return dict(order=query(store, 'work_status', dict(order='DEMO-W1')),
                transfer=query(store, 'transfer_status', dict(transfer='DEMO-T1')),
                shift=query(store, 'shift', dict(station=south)))
