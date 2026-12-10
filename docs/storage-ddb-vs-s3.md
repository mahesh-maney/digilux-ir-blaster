# IR codes: why DynamoDB, not S3

**Decision:** keep learned and approved IR codes in DynamoDB (`digilux-ir-submissions` and `digilux-ir-codes`).

## The question
Could we store codes as S3 files (one file per model, one bucket for submissions and one for master) instead of a database?

## What decides it
End users submit codes and a reviewer must approve each one. So the core of the system is a **review queue of small records**, not file storage.

| Need | DynamoDB | S3 |
|---|---|---|
| **Approve in one step:** mark the submission APPROVED, write the master code, add catalog entries, supersede the old code | One transaction across up to 100 items: all or nothing | Each object changes atomically, but several objects can't change together. A failure halfway leaves them out of step unless we build our own recovery |
| **Review list:** pending items, oldest first, filtered by brand, paged | One query on a secondary index | Lists keys by prefix only, with no index on the contents. Status inside the object means reading every object; status in the key means copy + delete (no rename) to change it |
| **Many users send the same code** | Atomic counter update on one record, no read first | Read, modify, write back the whole object, retry on collision. The most popular codes get the most contention |
| **Rules such as "approve only if PENDING" or "insert only if no master"** | Conditions checked by the database | The only check is whether the whole object changed; the rules live in our code |
| **Write unit** | One record per button | A whole model file (up to ~100 buttons) rewritten on every approval |
| **Retention:** rejected rows deleted 90 days after review | Expiry time set per record | Lifecycle rules count from object creation, so another job would be needed |
| **Latency per request** | Single-digit ms | Tens of ms; read-modify-write doubles it |

Not deciding factors (solvable in either design): normalising names, audit records, retry logic.

**S3 is the right tool for** large files over 400 KB, whole-file distribution to many readers (CDN), and archives. None of these is our core need.

## Cost (Mumbai, ap-south-1 list prices, 9 Dec 2026)

| Price | DynamoDB on-demand | S3 Standard |
|---|---|---|
| Write | $0.71 / million write units | $5.00 / million PUT, COPY, LIST |
| Read | $0.1425 / million read units | $0.40 / million GET |
| Storage | $0.285 / GB-month (+ $0.228 backup) | $0.025 / GB-month |

| Monthly load | Pilot | Growth | Large |
|---|---:|---:|---:|
| Controllers | 1k | 100k | 1M |
| Learns | 20k | 1M | 10M |
| Approvals + rejections | 5k | 50k | 200k |
| App catalog reads | 100k | 5M | 50M |
| Model downloads | 5k | 300k | 3M |
| **DynamoDB / month** | **$0.38** | **$14** | **$139** |
| **S3 / month** | **$0.68** | **$31** | **$310** |

- S3 costs more here only because each catalog read is a LIST ($5/million). Serving the catalog from static files would bring S3 to about $60/month at the largest load, below DynamoDB.
- Storage is ~20× cheaper per GB on S3; DynamoDB storage can be roughly halved if needed (a slimmer index, the Standard-IA table class).
- **Either way it is under ₹30,000 a month at 1M controllers. Cost is neutral; the technical needs above decide.**

*Storage-layer cost only. Lambda, API Gateway and data transfer are the same in both designs and not included. List prices, not a bill.*
