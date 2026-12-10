"""Every kind of offsite store is declared once (vmbackup.offsitestores, TODO P39):
the same copy goes to Backblaze B2, Amazon S3 or another S3 store, and only the
region and the storage class differ."""

import pytest

from vmbackup import offsite, offsitestores, s3lite
from vmbackup.protocol import build_job, job_problem

B2 = "https://s3.us-east-005.backblazeb2.com"
AWS = "https://s3.eu-west-1.amazonaws.com"


def settings(expire_days=36, **section):
    return offsitestores.settings(section, expire_days=expire_days)


def test_the_store_is_told_by_its_endpoint_or_named():
    assert offsitestores.store_for(B2).name == "b2"
    assert offsitestores.store_for(AWS).name == "aws"
    assert offsitestores.store_for("https://s3.eu-central-2.wasabisys.com").name == "s3"
    assert offsitestores.store_for("https://minio.example", "aws").name == "aws"
    with pytest.raises(ValueError, match="offsite.store 'gcs'"):
        offsitestores.store_for(B2, "gcs")


def test_a_b2_job_carries_nothing_new():
    # An agent older than this takes it unchanged: the endpoint says the region.
    assert settings(endpoint=B2) == {}


def test_amazon_s3_is_signed_for_the_region_it_is_in():
    assert settings(endpoint=AWS) == {}, "a regional endpoint says it, as an older agent reads it too"
    # A dual-stack endpoint an older agent would misread, and the global one that names none.
    assert settings(endpoint="https://s3.dualstack.eu-west-1.amazonaws.com") == {"region": "eu-west-1"}
    with pytest.raises(ValueError, match="needs a region"):
        settings(endpoint="https://s3.amazonaws.com")
    assert settings(endpoint="https://s3.amazonaws.com", region="ap-south-1") == {"region": "ap-south-1"}
    with pytest.raises(ValueError, match="not a region name"):
        settings(endpoint=AWS, region="eu west 1")


def test_a_storage_class_must_be_the_stores_readable_and_not_billed_past_a_copys_life():
    assert settings(endpoint=AWS, storage_class="standard_ia") == {"storage_class": "STANDARD_IA"}
    with pytest.raises(ValueError, match="at least 90 days"):
        settings(endpoint=AWS, storage_class="GLACIER_IR")
    assert settings(expire_days=120, endpoint=AWS, storage_class="GLACIER_IR") == {"storage_class": "GLACIER_IR"}
    with pytest.raises(ValueError, match="restore request"):
        settings(expire_days=400, endpoint=AWS, storage_class="DEEP_ARCHIVE")
    with pytest.raises(ValueError, match="Backblaze B2 offers none"):
        settings(endpoint=B2, storage_class="STANDARD")


def test_the_job_carries_them_and_the_agent_checks_them(tmp_path):
    (tmp_path / "c.pem").write_text("-----BEGIN CERTIFICATE-----\nx\n-----END CERTIFICATE-----\n")
    config = tmp_path / "config.yaml"
    config.write_text(f"offsite:\n  endpoint: https://s3.amazonaws.com\n  bucket: b\n  region: eu-west-1\n"
                      f"  storage_class: STANDARD_IA\n  recipient: {tmp_path / 'c.pem'}\n  sites: [S]\n")
    params = offsite.job_params(str(config), "S")
    assert (params["region"], params["storage_class"]) == ("eu-west-1", "STANDARD_IA")
    assert job_problem(build_job(job_id="j", agent="S", kind="offsite", params=params, manager="m"), agent="S") is None
    for bad, said in (({"region": "EU/1"}, "region must be"), ({"storage_class": "x; rm"}, "storage_class must be")):
        job = build_job(job_id="j", agent="S", kind="offsite", manager="m",
                        params={"endpoint": AWS, "bucket": "b", **bad})
        assert said in (job_problem(job, agent="S") or "")


def test_the_desk_is_given_the_region_too(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("offsite:\n  endpoint: https://s3.amazonaws.com\n  bucket: b\n  region: eu-west-1\n  sites: [S]\n")
    desk = offsite.desk_settings(type("C", (), {"path": str(config)})(), {"vmware": "S"})
    assert desk == {"endpoint": "https://s3.amazonaws.com", "bucket": "b", "sites": ["S"], "region": "eu-west-1"}


def test_new_objects_are_put_in_the_class_and_locked():
    store = s3lite.S3(AWS, "b", "k", "s", storage_class="STANDARD_IA")
    assert store.new_object_headers(None) == {"x-amz-storage-class": "STANDARD_IA"}
    assert s3lite.S3(B2, "b", "k", "s").new_object_headers(None) == {}, "B2's own class: nothing sent"
    assert store.region == "eu-west-1" and s3lite.S3(AWS, "b", "k", "s", region="us-west-2").region == "us-west-2"
