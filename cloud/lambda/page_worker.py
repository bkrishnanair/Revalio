import os

try:
    import boto3
    from botocore.exceptions import ClientError
except ImportError:  # pragma: no cover - allows running local unit tests without boto3
    boto3 = None
    ClientError = Exception

_dynamodb = None


def _get_table():
    global _dynamodb
    if _dynamodb is None:
        _dynamodb = boto3.resource("dynamodb")
    return _dynamodb.Table(os.environ["RESULTS_TABLE_NAME"])


def record_page(table, job_id, page_no):
    area_sqft = page_no * 10
    try:
        table.put_item(
            Item={
                "job_id": job_id,
                "page_no": page_no,
                "area_sqft": area_sqft,
            },
            ConditionExpression="attribute_not_exists(job_id) AND attribute_not_exists(page_no)",
        )
        status = "created"
    except ClientError as exc:
        code = getattr(exc, "response", {}).get("Error", {}).get("Code")
        if code != "ConditionalCheckFailedException":
            raise
        status = "already_exists"
    return {
        "job_id": job_id,
        "page_no": page_no,
        "area_sqft": area_sqft,
        "status": status,
    }


def lambda_handler(event, context):
    job_id = str(event["job_id"])
    page_no = int(event["page_no"])
    return record_page(_get_table(), job_id, page_no)
