"""Temporary: can this account use the capacity report, and how often?"""
import time, oci
cfg = oci.config.from_file(); t = cfg["tenancy"]
comp = oci.core.ComputeClient(cfg, retry_strategy=oci.retry.NoneRetryStrategy())
ads = [a.name for a in oci.identity.IdentityClient(cfg).list_availability_domains(t).data]
print("zones:", len(ads), flush=True)
m = oci.core.models
def shape(s, o=None, g=None):
    c = m.CapacityReportInstanceShapeConfig(ocpus=o, memory_in_gbs=g) if o else None
    return m.CreateCapacityReportShapeAvailabilityDetails(instance_shape=s, instance_shape_config=c)
A = "VM.Standard.A1.Flex"
def ask(shapes):
    try:
        r = comp.create_compute_capacity_report(m.CreateComputeCapacityReportDetails(
            compartment_id=t, availability_domain=ads[0], shape_availabilities=shapes)).data
        return [(x.instance_shape[12:], x.instance_shape_config and (x.instance_shape_config.ocpus, x.instance_shape_config.memory_in_gbs), x.availability_status, x.available_count) for x in r.shape_availabilities]
    except oci.exceptions.ServiceError as e:
        return f"error {e.status} {e.code}"
for s in ([shape(A, 2, 12)], [shape(A, 1, 6)], [shape(A, 1, 2)], [shape("VM.Standard.E2.1.Micro")]):
    print(ask(s), flush=True); time.sleep(5)
both = [shape(A, 2, 12), shape(A, 1, 6)]
for gap, n in ((20, 9), (10, 12)):
    for i in range(n):
        print(f"gap {gap}s #{i+1}", time.strftime("%H:%M:%S"), ask(both), flush=True); time.sleep(gap)
