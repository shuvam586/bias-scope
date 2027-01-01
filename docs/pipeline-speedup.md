# How the pipeline got faster

A full run went from about 90 minutes (a typical late-October run) to about 7.

| Stage of the new run | Time |
|---|---|
| Install | 1m 03s |
| Articles (feeds, clustering, headlines, downloads, database) | 2m 52s |
| Summaries | 2m 45s |

All the changes are in [PR #1](https://github.com/shuvam586/bias-scope/pull/1).

## 1. Cluster first, download later

**Files:** `backend/app/ingestion/rss.py`, `backend/app/article_pipeline.py`

**Before:** `fetch_feed()` downloaded the full text of every article while reading the feeds, one at a time. That was 4,000+ downloads, and about 90% of those articles were discarded after clustering.

**Now:** there are two phases:

1. `fetch_feed()` only parses the RSS: title, link, date and summary.
2. `enrich_articles()` downloads the full text after clustering, for the ~400 articles that were kept.

This is safe because clustering only uses titles and dates, never the full text.

**How the downloads are scheduled:**

- Up to 16 run at once, with at most 2 per site so no outlet gets hammered.
- Each site has its own queue, and a download is only handed to a worker once its site has a free slot. Otherwise, all 16 workers could get stuck waiting on the same busy site.
- Google News links take two steps: decode the real URL, then queue the article under its real site.
- If a download fails, the article keeps its RSS text.

The feeds are also read in parallel, with 4 workers for Google News (to avoid rate limits) and 12 for the rest. Event images are fetched by 10 workers.

## 2. Parallel LLM calls with a shared limiter

**Files:** `backend/app/llm.py`, `backend/app/summary_generation.py`, `ml/cluster.py`

**Before:** about 100 calls (50 headlines, 50 summaries) ran one after another, with a 3-second pause after each. Almost all of that time was spent waiting for NVIDIA to respond.

**Now:** a thread pool runs 4 calls at once. Here's the idea with 2 workers:

```python
from concurrent.futures import ThreadPoolExecutor
import threading, time

def task(n):
    print(f"task {n} running on {threading.current_thread().name}")
    time.sleep(1)              # pretend to wait on a network call
    return n * 10

# A pool of 2 reusable threads
with ThreadPoolExecutor(max_workers=2, thread_name_prefix="worker") as ex:
    # submit() queues the task and returns a Future immediately
    futures = [ex.submit(task, i) for i in range(4)]

    # result() waits until that task is finished
    print([f.result() for f in futures])   # [0, 10, 20, 30]
# leaving the 'with' block waits for all tasks, then shuts the pool down
```

Typical output (the order within each pair can vary):

```
task 0 running on worker_0
task 1 running on worker_1
task 2 running on worker_0     <- same thread, reused
task 3 running on worker_1
[0, 10, 20, 30]
```

Tasks 0 and 1 start right away, while 2 and 3 wait in the queue until a worker is free. The four 1-second tasks take about 2 seconds in total instead of 4.

**In BiasScope:** each task is one LLM call, with 4 workers instead of 2. Each summary is saved as soon as it's ready, and database writes stay on the main thread so workers never share the Supabase client.

**Why it also needs a limiter:** the pool controls how many calls run at once, not how many start per minute. With fast responses, 4 workers could easily go over NVIDIA's limit. Before sending, every call therefore waits for a slot from a shared limiter, which spaces requests about 1.7 seconds apart (35 per minute). A lock makes sure two threads can't take the same slot.

**When a call fails:**

- Each attempt times out after 60 seconds, and a call gets up to 4 attempts with growing delays between them.
- A 429 ("too many requests") pauses all the workers, because the limit applies to the whole account.

## 3. A faster model setup

**File:** `backend/app/llm.py`

The old model (`openai/gpt-oss-20b`) was retired, so the pipeline now uses `nvidia/nemotron-3.5-lightning-30b-a3b` with reasoning turned off:

```python
LLM_EXTRA_BODY = {"chat_template_kwargs": {"enable_thinking": False}}
```

A reasoning model writes hidden "thinking" tokens before its answer, and response time depends heavily on how many tokens are generated. With reasoning on, a test call took 42 seconds. Headlines and summaries don't need it, and the thinking can also use up the token limit before the answer starts.

## 4. Faster clustering

**File:** `ml/cluster.py`

On 2,447 headlines, clustering went from 56 seconds to 7 and produced identical events.

**Embeddings:** titles were embedded one at a time. They now go to the model in batches of 64, which avoids repeating the same overhead for every title:

```python
article_embeddings = clust_model.encode(
    df["title"].tolist(),
    batch_size=ENCODE_BATCH_SIZE,   # 64
    show_progress_bar=False
)
```

**Date similarity:** every pair of articles gets a score of `exp(-days_apart / 30)`. This used two nested Python loops, or about 6 million steps for 2,447 headlines. NumPy now computes a whole row at once:

```python
for i in range(number_of_articles):
    days_difference = np.abs(
        (dates[i] - dates).astype("timedelta64[D]").astype(int)
    )
    temporal_similarity[i] = np.exp(-days_difference / TIME_DECAY_DAYS)
```

It still compares every pair, but the work happens in compiled code instead of Python. Going row by row also keeps memory use down.

The similarity formula (90% title, 10% date) and the HDBSCAN settings didn't change.

## 5. Quicker setup on GitHub Actions

**File:** `.github/workflows/update-news.yml`

- **CPU-only PyTorch:** `sentence-transformers` was pulling in the GPU build, with about 3 GB of cached packages for a GPU the runner doesn't have. The CPU build is now installed first, so pip sees the requirement as already met.
- **New pip cache:** its key depends on the requirements files and the workflow, so it refreshes when they change. It replaces the built-in cache, which could have restored the old 3 GB one.

Two other settings protect the runs rather than speed them up: runs can't overlap, since they write to the same database, and a stuck run is stopped after 120 minutes.
