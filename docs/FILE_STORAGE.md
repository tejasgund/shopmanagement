# File storage — server disk or S3

Meter photos and agreement files can be kept on **this server's disk** (default)
or in an **S3 bucket** (AWS S3, Cloudflare R2, MinIO). Admin → **Settings →
File storage**. Code: `services/file_storage.py`, `routers/storage.py`.

## How switching stays safe

* Every file row records where its file is (`meter_readings.photo_storage`,
  `agreement_documents.storage`: `NULL`/`local` or `s3`). Reads and deletes go
  there, whatever the setting says now. The setting only decides where **new**
  uploads go — so you can switch at any time, in either direction.
* Switching to S3 (or changing S3 details) runs a connection test first
  (write → read → delete a small file). If it fails, nothing is saved.
* While any file is in S3, the bucket / endpoint / folder cannot be changed —
  move the files back first.
* If S3 is down, an upload is **refused** (tenant sees "try again"); it is never
  quietly saved somewhere else.

## Move files

Settings → File storage → **Move N file(s) → S3** (or → this server). Each file
is copied, the copy's size checked, then the row switched — one at a time, so it
can be stopped and started again. The old copy is kept unless "Delete the old
copy" is ticked. Same from the command line (good for thousands of files):

```
docker exec <container> python -m services.file_storage status
docker exec <container> python -m services.file_storage test
docker exec <container> python -m services.file_storage migrate --to s3
docker exec <container> python -m services.file_storage migrate --to local --delete-source
```

## AWS S3 setup (once)

1. S3 → **Create bucket**, region **ap-south-1 (Mumbai)**, keep **Block all public access ON**.
2. IAM → user (or a Kubernetes IAM role) with only this policy:

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"],
    "Resource": "arn:aws:s3:::YOUR-BUCKET/*"
  }]
}
```

3. Create an access key for that user → paste bucket, region, key and secret in
   Settings → File storage → **Test connection** → **Save storage**.
4. Optional: turn on **Versioning** on the bucket (protects against accidental deletes).

Cloudflare R2: endpoint `https://<account-id>.r2.cloudflarestorage.com`, region `auto`.
MinIO: endpoint `https://minio.example.com`, tick **Path-style addressing**.
Access key may be left blank when the server already has credentials (IAM role /
`AWS_ACCESS_KEY_ID` environment variables).

## Kubernetes / several servers

Local disk is per pod — set `STORAGE_LOCAL_DISABLED=true` in the pods' environment.
Uploads to local disk are then refused (instead of being lost when the pod
restarts) and "This server's disk" cannot be chosen. Choose S3 and move the
existing files **before** scaling to more than one pod.
