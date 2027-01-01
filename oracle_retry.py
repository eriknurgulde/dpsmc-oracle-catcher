"""DPSMC: keep asking Oracle (Stockholm) for the free ARM server until it gets one.

Run:  python oracle_retry.py
Stops by itself once the server exists. Writes the server's public IP to server-ip.txt.
Uses ~/.oci/config (API key in keys/oci_api_key.pem).
"""
import time, datetime, pathlib, sys, os
import oci

HERE = pathlib.Path(__file__).parent
SSH_PUB = (HERE / "keys" / "dpsmc.pub").read_text().strip()
NAME = "dpsmc"
SHAPES = [(2, 12), (1, 6)]   # try the full free size first, then the smaller one
WAIT = 120                   # shortest gap between launch requests (Oracle allows about one per 2 min)
POLL = 20                    # seconds between "is there space?" checks (these don't use up launch requests)
BLIND_WAIT = 300             # ask for a server this often even if the check says there is no space
MAX_RUNTIME = int(os.environ.get("MAX_RUNTIME", "0"))  # GitHub Actions: stop after this many seconds (0 = never)
CI = bool(os.environ.get("GITHUB_ACTIONS"))
START = time.time()

cfg = oci.config.from_file()
tenancy = cfg["tenancy"]
idn = oci.identity.IdentityClient(cfg)
net = oci.core.VirtualNetworkClient(cfg)
comp = oci.core.ComputeClient(cfg)


def log(msg):
    line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    print(line, flush=True)
    with open(HERE / "oracle_retry.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")


def ensure_network():
    vcns = [v for v in net.list_vcns(tenancy).data
            if v.display_name == "dpsmc-vcn" and v.lifecycle_state == "AVAILABLE"]
    if vcns:
        vcn = vcns[0]
    else:
        log("Creating network dpsmc-vcn")
        vcn = net.create_vcn(oci.core.models.CreateVcnDetails(
            compartment_id=tenancy, cidr_blocks=["10.0.0.0/16"],
            display_name="dpsmc-vcn", dns_label="dpsmc")).data
        vcn = oci.wait_until(net, net.get_vcn(vcn.id), "lifecycle_state", "AVAILABLE").data

    igws = net.list_internet_gateways(tenancy, vcn_id=vcn.id).data
    igw = igws[0] if igws else net.create_internet_gateway(oci.core.models.CreateInternetGatewayDetails(
        compartment_id=tenancy, vcn_id=vcn.id, is_enabled=True, display_name="dpsmc-igw")).data

    rt = net.get_route_table(vcn.default_route_table_id).data
    if not any(r.destination == "0.0.0.0/0" for r in rt.route_rules):
        net.update_route_table(rt.id, oci.core.models.UpdateRouteTableDetails(route_rules=rt.route_rules + [
            oci.core.models.RouteRule(destination="0.0.0.0/0", destination_type="CIDR_BLOCK",
                                      network_entity_id=igw.id)]))

    sl = net.get_security_list(vcn.default_security_list_id).data
    rules = list(sl.ingress_security_rules)
    have = {r.tcp_options.destination_port_range.min for r in rules
            if r.protocol == "6" and r.tcp_options and r.tcp_options.destination_port_range}
    for port in (22, 25565, 8443):
        if port not in have:
            rules.append(oci.core.models.IngressSecurityRule(
                protocol="6", source="0.0.0.0/0",
                tcp_options=oci.core.models.TcpOptions(
                    destination_port_range=oci.core.models.PortRange(min=port, max=port))))
    net.update_security_list(sl.id, oci.core.models.UpdateSecurityListDetails(ingress_security_rules=rules))

    subs = [s for s in net.list_subnets(tenancy, vcn_id=vcn.id).data if s.display_name == "dpsmc-subnet"]
    if subs:
        return subs[0]
    log("Creating subnet dpsmc-subnet")
    sub = net.create_subnet(oci.core.models.CreateSubnetDetails(
        compartment_id=tenancy, vcn_id=vcn.id, cidr_block="10.0.0.0/24",
        display_name="dpsmc-subnet", dns_label="sub")).data
    return oci.wait_until(net, net.get_subnet(sub.id), "lifecycle_state", "AVAILABLE").data


def find_image():
    imgs = comp.list_images(tenancy, operating_system="Canonical Ubuntu", operating_system_version="24.04",
                            shape="VM.Standard.A1.Flex", sort_by="TIMECREATED", sort_order="DESC").data
    imgs = [i for i in imgs if "Minimal" not in i.display_name]
    if not imgs:
        sys.exit("No Ubuntu 24.04 ARM image found")
    log(f"Image: {imgs[0].display_name}")
    return imgs[0].id


def existing():
    for i in comp.list_instances(tenancy, display_name=NAME).data:
        if i.lifecycle_state not in ("TERMINATED", "TERMINATING"):
            return i
    return None


def sizes_with_space(ad):
    """Ask Oracle which sizes have space right now. Returns None if the check itself failed."""
    m = oci.core.models
    try:
        report = comp.create_compute_capacity_report(
            m.CreateComputeCapacityReportDetails(
                compartment_id=tenancy, availability_domain=ad,
                shape_availabilities=[m.CreateCapacityReportShapeAvailabilityDetails(
                    instance_shape="VM.Standard.A1.Flex",
                    instance_shape_config=m.CapacityReportInstanceShapeConfig(ocpus=o, memory_in_gbs=g))
                    for o, g in SHAPES]),
            retry_strategy=oci.retry.NoneRetryStrategy()).data
    except (oci.exceptions.ServiceError, oci.exceptions.RequestException) as e:
        log(f"Space check failed ({getattr(e, 'status', 'network')})")
        return None
    free = {(a.instance_shape_config.ocpus, a.instance_shape_config.memory_in_gbs)
            for a in report.shape_availabilities if a.availability_status == "AVAILABLE"}
    return [s for s in SHAPES if s in free]


def public_ip(inst):
    for a in comp.list_vnic_attachments(tenancy, instance_id=inst.id).data:
        v = net.get_vnic(a.vnic_id).data
        if v.public_ip:
            return v.public_ip
    return None


def set_result(value):
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"result={value}\n")


def main():
    inst = existing()
    if inst and CI:
        log("A dpsmc server already exists; nothing to do.")
        set_result("exists")
        return
    if not inst:
        subnet = ensure_network()
        image = find_image()
        ads = [a.name for a in idn.list_availability_domains(tenancy).data]
        n = checks = 0
        k = 0   # which size to ask for blindly; only moves on after Oracle really answered
        # The previous run may have asked just before it ended, so count from the start of this one.
        last_launch = START if CI else 0
        while not inst:
            for ad in ads:
                free = sizes_with_space(ad)
                checks += free is not None
                since = time.time() - last_launch
                if free:
                    log(f"SPACE FOUND for {free}")
                # Space: ask as soon as Oracle allows. No space: ask now and then, in case the check is wrong.
                # Check broken: ask at the old pace.
                if since < (BLIND_WAIT if free == [] else WAIT):
                    continue
                inst = existing()   # another copy of this script may have caught it
                if inst:
                    if CI:
                        log("A dpsmc server already exists; nothing to do.")
                        set_result("exists")
                        return
                    break
                n += 1
                ocpu, mem = free[0] if free else SHAPES[k % len(SHAPES)]
                last_launch = time.time()
                try:
                    inst = comp.launch_instance(oci.core.models.LaunchInstanceDetails(
                        compartment_id=tenancy, availability_domain=ad, display_name=NAME,
                        shape="VM.Standard.A1.Flex",
                        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                            ocpus=ocpu, memory_in_gbs=mem),
                        source_details=oci.core.models.InstanceSourceViaImageDetails(
                            image_id=image, boot_volume_size_in_gbs=50),
                        create_vnic_details=oci.core.models.CreateVnicDetails(
                            subnet_id=subnet.id, assign_public_ip=True),
                        metadata={"ssh_authorized_keys": SSH_PUB})).data
                    log(f"SUCCESS: server created with {ocpu} OCPU / {mem} GB in {ad}")
                    break
                except oci.exceptions.ServiceError as e:
                    if e.status == 429:
                        log("Oracle says too many requests; slowing down")
                    elif "capacity" in (e.message or "").lower():
                        log(f"Try {n}: no capacity for {ocpu} OCPU / {mem} GB")
                        k += 1
                    else:
                        log(f"Try {n}: error {e.status} {e.code}: {e.message}")
                        if e.status in (400, 401, 404):
                            raise
            if not inst:
                if MAX_RUNTIME and time.time() - START > MAX_RUNTIME:
                    log(f"Time is up for this run after {checks} space checks; the next run continues.")
                    set_result("waiting")
                    return
                time.sleep(POLL)

    if CI:   # keep the IP out of public GitHub logs
        log("SUCCESS: the server is now in the Oracle account.")
        set_result("created")
        return
    log("Waiting for the server to start...")
    inst = oci.wait_until(comp, comp.get_instance(inst.id), "lifecycle_state", "RUNNING",
                          max_wait_seconds=900).data
    ip = public_ip(inst)
    (HERE / "server-ip.txt").write_text(f"{ip}\n")
    log(f"READY: server {NAME} is running, public IP {ip}")


if __name__ == "__main__":
    main()
