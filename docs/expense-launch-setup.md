# Expense system: launch setup (receipts on Backblaze B2, persistent database)

Nothing here has been created yet. Steps 1–5 happen in a free Backblaze account, and steps 6–7
change production settings on Render. Each one waits for your go-ahead. Paid items are left to
the very end.

## Estimated monthly cost (check before creating anything)

| Item | Estimate | Notes |
|---|---|---|
| Backblaze B2 storage | **free up to 10 GB** | 1,500 receipts a month at about 0.5 MB each comes to about 9 GB after a year. Above 10 GB it costs about **USD 6.95 per TB per month**, so 20 GB would be about USD 0.07 a month. |
| Uploads and opening receipts | **free** | Downloads are free up to three times the amount stored each month, which opening receipts stays far below. |
| Encryption (SSE-B2) and old versions | **free** | B2 keeps every version of a file. Receipts are named by their fingerprint and never overwritten, so extra versions are rare. |
| Render persistent disk, 1 GB (database) | **USD 0.25 a month** | The only paid item, and it is added last. It needs a paid instance. If the service is already on a paid plan, nothing else changes. |

**Total:** USD 0 for receipts until they pass 10 GB, plus USD 0.25 a month for the Render disk at
launch. These are list prices as of late 2026. Confirm them on backblaze.com/cloud-storage/pricing
and render.com/pricing before you create anything.

## Backblaze B2 (receipts)

1. Create a Backblaze account. **Choose the EU Central region when signing up**, because the
   region can't be changed later and EU Central is the closest to the UAE. No card is needed for
   the free 10 GB. If a card is added later, set a cap under *Caps & Alerts* (for example USD 1
   a day).
2. Create a bucket, for example `example-receipts-<random>`:
   - Files in bucket: **Private**
   - Default encryption: **Enable (SSE-B2)**
   - Lifecycle: *Keep all versions of the file* (the default)
3. Optional: *Object Lock* would make receipts undeletable for a set time, even by you. It is
   hard to undo, so decide this deliberately.
4. Create an **Application Key** that can reach **this bucket only**, with the capabilities
   `listAllBucketNames`, `listBuckets`, `listFiles`, `readFiles`, `writeFiles` and
   `readBucketEncryption`, and **no `deleteFiles`**. The website's *Read and Write* option also
   allows deleting, so this key is made with Backblaze's command-line tool (`b2 key create`),
   which I can prepare for you. Backblaze shows the key once.
   Paste it only into Render (step 7), never into chat or a file.
5. Note the bucket's **S3 endpoint** shown on the bucket page, for example
   `s3.eu-central-003.backblazeb2.com`. The middle part (`eu-central-003`) is the region.

The website checks the bucket itself at least every 10 minutes while uploading. If the bucket is
public or encryption is off, it refuses to store receipts and emails the owner.

## Render (production settings: needs your explicit approval)

6. **Persistent database (paid, last):** add a **Disk** to the web service, 1 GB, mounted at
   `/var/data`. Then set `DATA_DIR=/var/data` and `DATA_DIR_PERSISTENT=1`. The encrypted GitHub
   backup keeps running as a second copy. Note: a service with a disk can't do zero-downtime
   deploys, so each deploy has a few seconds of downtime.
7. **Receipts:** set
   - `RECEIPT_STORE=s3`
   - `RECEIPT_S3_BUCKET=<bucket name>`
   - `RECEIPT_S3_REGION=eu-central-003` (your region from step 5)
   - `RECEIPT_S3_ENDPOINT=https://s3.eu-central-003.backblazeb2.com`
   - `AWS_ACCESS_KEY_ID=<the key's keyID>` and `AWS_SECRET_ACCESS_KEY=<the applicationKey>`
     (the names say AWS because B2 speaks the same protocol)

   Leave `EXPENSES_ENABLED` unset for now.

## Proof before launch (on a separate test setup with fake data)

8. Use a second, test bucket and a test Render service from the `feature/expense-management`
   branch with `EXPENSES_ENABLED=1`. Then check:
   - Enter an expense with a receipt, return it, resubmit it and approve it. Open the receipt.
   - **Restart the service:** the receipt still opens and the totals are unchanged.
   - **Restore:** take a backup copy and run `python -m app.restore_check restored.db`. Every
     receipt must be found unchanged in the bucket, branch shares must add up, and the history
     must be unbroken. Then remove the database so it restores from GitHub, and open the receipt
     and the totals again.
   - Break the key on purpose: uploads must be refused and the owner emailed.
9. After that passes, and with your approval: merge to `main` (this deploys), then set
   `EXPENSES_ENABLED=1` on the live service.

## Using Amazon S3 instead

The code also works with Amazon S3: leave `RECEIPT_S3_ENDPOINT` empty and set
`RECEIPT_S3_REGION=me-central-1`. The bucket then needs public access fully blocked, versioning on
and default encryption, and the site checks all three.
