import boto3

s3 = boto3.client("s3")


def save_invoice(path: str, key: str) -> None:
    s3.upload_file(path, "acme-invoices", key)
