import ydb.apps.dstool.lib.common as common

description = 'Set the relative PDisk I/O share of each VDisk in a storage group'


def add_options(p):
    common.add_group_ids_option(p, required=True)
    p.add_argument('--weight-per-mille', type=int, required=True, help='I/O weight from 1 to 1000 (500 = half)')
    common.add_basic_format_options(p)


def do(args):
    if not 1 <= args.weight_per_mille <= 1000:
        common.print_status(args, success=False, error_reason='Weight must be between 1 and 1000')
        raise SystemExit(1)

    groups = common.build_group_map(common.fetch_base_config())
    request = common.create_bsc_request(args)
    for group_id in dict.fromkeys(args.group_ids):
        if group_id not in groups:
            common.print_status(args, success=False, error_reason=f'Group {group_id} not found')
            raise SystemExit(1)
        cmd = request.Command.add().SetGroupIoWeight
        cmd.GroupId = group_id
        cmd.ExpectedGroupGeneration = groups[group_id].GroupGeneration
        cmd.WeightPerMille = args.weight_per_mille

    response = common.invoke_bsc_request(request)
    common.print_request_result(args, request, response)
    if not common.is_successful_bsc_response(response):
        raise SystemExit(1)
