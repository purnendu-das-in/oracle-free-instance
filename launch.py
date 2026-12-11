"""Try once to create the Always Free A1 instance. Idempotent. Prints one RESULT= line."""
import sys, time, oci

import os
CFG = {"user": os.environ["OCI_USER"], "tenancy": os.environ["OCI_TENANCY"], "fingerprint": os.environ["OCI_FINGERPRINT"],
       "key_file": os.environ["OCI_KEY_FILE"], "region": "ap-hyderabad-1"}
oci.config.validate_config(CFG)
TEN = CFG["tenancy"]
NAME = "always-free-a1"
OCPUS, MEM_GB, BOOT_GB = 2, 12, 50
SSH = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAILntj94521nRJcmx1olGPTBTFufNu++0vFuVRQ+r72HM oracle-free"
NONE = oci.retry.NoneRetryStrategy()

compute = oci.core.ComputeClient(CFG, timeout=(20, 90))
net = oci.core.VirtualNetworkClient(CFG, timeout=(20, 90))
ident = oci.identity.IdentityClient(CFG, timeout=(20, 90))


def done(result, detail=""):
    print(f"RESULT={result}")
    if os.environ.get("GITHUB_OUTPUT"):
        open(os.environ["GITHUB_OUTPUT"], "a").write(f"result={result}\n")
    if detail:
        print(detail)
    sys.exit(0)


def public_ip(inst):
    for _ in range(30):
        try:
            for a in compute.list_vnic_attachments(TEN, instance_id=inst.id).data:
                if a.vnic_id:
                    ip = net.get_vnic(a.vnic_id).data.public_ip
                    if ip:
                        return ip
        except oci.exceptions.ServiceError:
            pass
        time.sleep(10)
    return "not assigned yet (see the Oracle console)"


def existing():
    for i in oci.pagination.list_call_get_all_results(compute.list_instances, TEN).data:
        if i.shape == "VM.Standard.A1.Flex" and i.lifecycle_state in ("PROVISIONING", "STARTING", "RUNNING", "STOPPED", "STOPPING"):
            return i
    return None


def ensure_subnet():
    vcns = [v for v in net.list_vcns(TEN, display_name="free-vcn").data if v.lifecycle_state == "AVAILABLE"]
    if vcns:
        vcn = vcns[0]
    else:
        vcn = net.create_vcn(oci.core.models.CreateVcnDetails(
            compartment_id=TEN, display_name="free-vcn", cidr_blocks=["10.0.0.0/16"], dns_label="freevcn")).data
        oci.wait_until(net, net.get_vcn(vcn.id), "lifecycle_state", "AVAILABLE", max_wait_seconds=120)
    igws = [g for g in net.list_internet_gateways(TEN, vcn_id=vcn.id).data if g.lifecycle_state == "AVAILABLE"]
    if igws:
        igw = igws[0]
    else:
        igw = net.create_internet_gateway(oci.core.models.CreateInternetGatewayDetails(
            compartment_id=TEN, vcn_id=vcn.id, display_name="free-igw", is_enabled=True)).data
        oci.wait_until(net, net.get_internet_gateway(igw.id), "lifecycle_state", "AVAILABLE", max_wait_seconds=120)
    rt = net.get_route_table(vcn.default_route_table_id).data
    if not any(r.network_entity_id == igw.id for r in rt.route_rules):
        net.update_route_table(rt.id, oci.core.models.UpdateRouteTableDetails(route_rules=rt.route_rules + [
            oci.core.models.RouteRule(destination="0.0.0.0/0", destination_type="CIDR_BLOCK", network_entity_id=igw.id)]))
    subs = [s for s in net.list_subnets(TEN, vcn_id=vcn.id).data if s.lifecycle_state == "AVAILABLE"]
    if subs:
        return subs[0]
    sub = net.create_subnet(oci.core.models.CreateSubnetDetails(
        compartment_id=TEN, vcn_id=vcn.id, display_name="free-subnet", cidr_block="10.0.0.0/24",
        dns_label="freesub", prohibit_public_ip_on_vnic=False)).data
    oci.wait_until(net, net.get_subnet(sub.id), "lifecycle_state", "AVAILABLE", max_wait_seconds=120)
    return sub


def image_id():
    imgs = compute.list_images(TEN, operating_system="Canonical Ubuntu", operating_system_version="24.04",
                               shape="VM.Standard.A1.Flex", sort_by="TIMECREATED", sort_order="DESC").data
    imgs = [i for i in imgs if "Minimal" not in i.display_name]
    if not imgs:
        done("FATAL", "No Ubuntu 24.04 ARM image found for VM.Standard.A1.Flex in this region.")
    return imgs[0].id


def main():
    inst = existing()
    if inst:
        done("CREATED", f"name={inst.display_name} state={inst.lifecycle_state} "
                        f"ocpus={inst.shape_config.ocpus} memory_gb={inst.shape_config.memory_in_gbs}")
    sub = ensure_subnet()
    img = image_id()
    ads = [a.name for a in ident.list_availability_domains(TEN).data]
    notes = []
    for ad in ads:
        details = oci.core.models.LaunchInstanceDetails(
            compartment_id=TEN, availability_domain=ad, display_name=NAME, shape="VM.Standard.A1.Flex",
            shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=OCPUS, memory_in_gbs=MEM_GB),
            source_details=oci.core.models.InstanceSourceViaImageDetails(image_id=img, boot_volume_size_in_gbs=BOOT_GB),
            create_vnic_details=oci.core.models.CreateVnicDetails(subnet_id=sub.id, assign_public_ip=True),
            metadata={"ssh_authorized_keys": SSH})
        try:
            inst = compute.launch_instance(details, retry_strategy=NONE).data
        except oci.exceptions.ServiceError as e:
            msg = str(e.message or "")
            if "capacity" in msg.lower() or e.status in (429, 502, 503, 504) or (e.status == 500 and e.code == "InternalError"):
                notes.append(f"{e.status} {e.code} {msg}")
                continue
            done("FATAL", f"{e.status} {e.code} {msg}")
        done("CREATED", f"name={inst.display_name} state={inst.lifecycle_state} ocpus={OCPUS} memory_gb={MEM_GB} boot_gb={BOOT_GB}")
    done("NO_CAPACITY", "\n".join(notes))


try:
    main()
except oci.exceptions.ServiceError as e:
    done("FATAL", f"{e.status} {e.code} {e.message}")
except (oci.exceptions.RequestException, oci.exceptions.ConnectTimeout, OSError) as e:
    done("NETWORK_BLOCKED", repr(e)[:400])
