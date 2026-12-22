# 16. Data licences: what we can publish

We wanted others to be able to rerun this benchmark on the same data, not only read our numbers. That raised a
question the benchmark itself could not answer: which parts of our data are we allowed to give away? This page
records what we found on 2026-12-21, from the data providers' own licence pages, and what we decided to publish.

**We are not lawyers.** Each statement below is marked as either:

- **Source:** what a licence or terms page says, with a link. We quote it or paraphrase it closely.
- **Our reading:** our interpretation, or a judgement call we made. Treat it as an engineer's reading, not legal
  advice. If you plan to redistribute this data commercially, check with counsel.

## What the tiers contain

The benchmark only needs ids, a few small attributes, vectors and edges. Some tier files also hold text that we
exported for convenience. No engine loads that text: the adapters read `gid`, `kind` and `year` from the node
files and `src`, `dst` (and `sim`) from the edge files.

| Tier | Vectors | Graph | Third-party or generated text in the files |
|---|---|---|---|
| S | 56,334 claim vectors | claims, 11,874 arXiv papers, 236,548 cited works; similar_to, has_claim, cites, refs | `nodes/claim.parquet: text` (LLM-written claim), `nodes/paper.parquet: title` (arXiv title) |
| M | 678,938 claim vectors | claims, 139,310 papers (OpenAlex ids), 1,475,494 cited works, 319,422 entities; plus responds_to, produced_by, mentions | `nodes/claim.parquet: text` (LLM-written claim), `nodes/paper.parquet: title, topics`, `nodes/entity.parquet: key` (LLM-extracted entity names) |
| L | 6,814,752 paper vectors | 25,941,724 paper nodes, 175,988,034 cites edges | none: OpenAlex work ids (`W…`), year, primary topic id (`T…`), citation edges |

Where the inputs came from:

- **L vectors:** Qwen3-Embedding-0.6B (1024 dimensions) embeddings of each OpenAlex work's title plus abstract.
  The citation edges, years and topic ids come from our mirror of the public OpenAlex snapshot (autumn 2026).
  The 6.8M works are the ones our research tool had already selected and embedded: its topic sets and arXiv papers.
- **S and M claims:** an LLM extracted short claims (finding, method, gap, and so on) from each paper's title and
  abstract. It did not read full texts. S is one topic's arXiv papers. M is the shared claim store: its papers are
  keyed by OpenAlex id and include arXiv preprints and journal articles. The M extraction used a hosted
  commercial model (Anthropic's Claude Haiku). Each claim text was then embedded with the same Qwen3 model.

## 1. OpenAlex

**Source.** OpenAlex says that "OpenAlex's own data is released under CC0"
([licenses](https://help.openalex.org/data/licenses.md)). It also says that "every record is released under a CC0
public-domain license", with no carve-out for personal use, and that "attribution is welcome but not required"
([pricing / reuse](https://help.openalex.org/hc/en-us/articles/24397762024087-Pricing)). The public snapshot bucket
contains a `LICENSE.txt` holding the CC0 1.0 legal code ([s3://openalex/LICENSE.txt](https://openalex.s3.amazonaws.com/LICENSE.txt)).
Section 4 of that code says the affirmer disclaims responsibility for clearing other people's rights in the work.

**Source.** The licences OpenAlex reports on works (its `license` fields) are "the licenses publishers and
repositories put on their copies of a work", tracked per location. They are not the licence of the OpenAlex
dataset ([licenses](https://help.openalex.org/data/licenses.md)).

**Source.** Abstracts are a special case. The work object documentation says: "OpenAlex does not ship plaintext
abstracts for legal reasons; reconstruct the abstract from the index"
([work object](https://help.openalex.org/api-entities/works/work-object)). Abstracts are shipped as an
`abstract_inverted_index` (each word mapped to its positions).

**Secondary sources.** Some publishers have had abstracts removed from OpenAlex: Springer Nature in November 2022
and Elsevier in November 2024, according to two analyses
([Kramer, "More open abstracts?"](https://bmkramer.github.io/SesameOpenScience_site/thought/202411_open_abstracts),
[Tay, "The petrol tank for AI discovery"](https://aarontay.substack.com/p/the-petrol-tank-for-ai-discovery)).
We did not verify this against OpenAlex's own change log.

**Our reading.**

- Ids, years, topic ids and reference lists are OpenAlex's own data, under CC0. Our L graph (`nodes/paper.parquet`,
  `edges/cites.parquet`) and the L filter attributes contain nothing else, so we can publish them.
- Abstract text is different. OpenAlex's CC0 waiver cannot waive rights that belong to someone else, and the
  inverted index and publisher takedowns suggest that OpenAlex itself treats abstracts as possibly
  publisher-owned. We therefore do not redistribute abstract text, and our tiers contain none.
- Anyone can rebuild L's inputs from the public snapshot: `aws s3 sync s3://openalex/data/... --no-sign-request`,
  with no account needed ([snapshot docs](https://help.openalex.org/download-all-data/openalex-snapshot)). One caveat
  for reproduction: a later snapshot will hold fewer abstracts for publishers that have opted out. A rebuild will
  therefore not match our vectors exactly.

## 2. arXiv

**Source.** arXiv applies CC0 to its metadata: "A Creative Commons CC0 1.0 Universal Public Domain Dedication will
apply to all metadata" ([arXiv licence help](https://info.arxiv.org/help/license/index.html)). The API terms say
the same: "You are free to use descriptive metadata about arXiv e-prints under the terms of the Creative Commons
Universal (CC0 1.0) Public Domain Declaration" ([API terms of use](https://info.arxiv.org/help/api/tou.html)).

**Source.** Papers (e-prints) carry per-paper licences that the submitter chooses: the arXiv perpetual
non-exclusive licence 1.0, CC BY 4.0, CC BY-SA 4.0, CC BY-NC-SA 4.0, CC BY-NC-ND 4.0, or CC0. Except under CC0,
"the original copyright holder retains ownership after posting on arXiv"
([arXiv licence help](https://info.arxiv.org/help/license/index.html)). The API terms add:

- "The redistribution of e-prints requires permission from the copyright holder."
- "The vast majority of e-prints are submitted under the arXiv.org non-exclusive right to distribute."
- You may "retrieve, store, and use the content of arXiv e-prints for your own personal use, or for research
  purposes", but must not "store and serve arXiv e-prints … unless you have the permission of the copyright holder".

Source: [API terms of use](https://info.arxiv.org/help/api/tou.html). The bulk data page says arXiv is "unable to
grant others the right to distribute arXiv articles"
([bulk data](https://info.arxiv.org/help/bulk_data.html)).

**Source.** The Kaggle bulk metadata that arXiv points to includes "article titles, authors, categories,
abstracts" ([bulk data](https://info.arxiv.org/help/bulk_data.html)). Each record has a `license` field.

**Our reading.**

- Titles, ids, categories and dates are arXiv metadata under CC0, so S's `nodes/paper.parquet` titles can be
  published. The benchmark does not use them, though.
- arXiv distributes abstracts as part of its CC0 metadata, both through OAI-PMH and in the Kaggle dataset. We
  read that as covering the abstracts, but no arXiv page we found says so in so many words.
- Full texts are out of scope. We never used them, and the default arXiv licence gives no one else a right to
  redistribute them.

## 3. The embedding model: Qwen3-Embedding-0.6B

**Source.** The model card lists the licence as `apache-2.0`. The default output dimension is 1024, and
user-defined dimensions from 32 to 1024 are supported
([Qwen/Qwen3-Embedding-0.6B](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B)). The card says nothing about
who owns the embeddings or how they may be used.

**Our reading.**

- Apache-2.0 governs the model weights and code. It places no restrictions on vectors you compute with the
  model, so the model licence does not stop us from publishing embeddings.
- The open question is the input. An embedding of a copyrighted abstract is 1,024 numbers, not a copy of the
  text, and we do not think publishing it reproduces the abstract's expression. There is one caveat:
  embedding-inversion research shows that text can be partly reconstructed from some embedding models'
  vectors ([Morris et al., "Text Embeddings Reveal (Almost) As Much As Text", arXiv:2310.06816](https://arxiv.org/abs/2310.06816)).
  We have not tested inversion against Qwen3-Embedding-0.6B. We judge the risk low for abstracts that were
  already public, but it is a judgement, not a fact.

## 4. LLM-written claim text

**Source.** Anthropic's Commercial Terms say the customer "owns its Outputs" and that "Anthropic hereby assigns
to Customer its right, title and interest (if any) in and to Outputs"
([Commercial Terms](https://www.anthropic.com/legal/commercial-terms)). The same terms make the customer
responsible for checking outputs before using or sharing them.

**Source.** CC licences with NoDerivatives forbid sharing adaptations: "You do not have permission under this
Public License to Share Adapted Material" ([CC BY-NC-ND 4.0 legal code, §3(a)(1)](https://creativecommons.org/licenses/by-nc-nd/4.0/legalcode.en)).
The licences do not restrict uses that "could lawfully be made without permission" (§8(1)), such as using facts.

**Our reading.**

- A provider's terms only settle rights between us and the provider. They cannot clear the rights of the
  authors or publishers of the abstracts the claims were extracted from.
- Each claim is a short, reworded statement of one point from an abstract. For example: "The work studies a
  tertiary amine as a regenerable buffer for converting magnesium silicate to magnesium carbonate." Facts and
  ideas are not protected by copyright, but a close paraphrase of a sentence can still count as an adaptation.
  Where it falls depends on the jurisdiction and the case.
- By source licence:
  - CC0 and CC BY papers: sharing claims with attribution is clearly allowed.
  - CC BY-SA papers: allowed with attribution, under the same licence.
  - CC BY-NC-SA papers: allowed for non-commercial use only, under the same licence.
  - CC BY-NC-ND papers: adapted material may not be shared at all.
  - arXiv default licence, and journal articles under publisher copyright: we would rely on copyright exceptions,
    and those vary by jurisdiction.
- The EU's text-and-data-mining exceptions ([Directive (EU) 2019/790, Art. 3 and 4](https://eur-lex.europa.eu/eli/dir/2019/790/oj))
  cover making copies in order to mine. As we read them, they do not cover publishing what you extracted.
- Per-paper licences are available for a filtered release: arXiv metadata has a `license` field, and OpenAlex
  reports `best_oa_license` and `primary_license` per work. Our OpenAlex mirror keeps those columns.

## Recommendation

| What | Publish? | Why |
|---|---|---|
| Benchmark code (`bench/`) | Yes | Our own work; pick an open-source licence for the repository. |
| Results, manifests, `gt_graph.json` | Yes, after the publication scrub | Our measurements. They contain ids and counts, but also host names (see the scrub list). |
| **L tier** (vectors, `nodes/paper.parquet`, `edges/cites.parquet`, queries, ground truth) | **Yes** | Ids, years, topic ids and citations are OpenAlex CC0 data. The vectors were made with an Apache-2.0 model from abstracts that were public, and no text is included. Credit OpenAlex and name the snapshot. About 28 GB: `vectors.parquet` 26.7 GB, `cites.parquet` 1.0 GB, `paper.parquet` 0.26 GB. |
| S and M **structure** (vectors, ids, `kind`, `year`, edges, ground truth) | Yes, without the text columns | The benchmark never reads `text`, `title`, `topics` or the entity names. Drop those columns, or replace the entity `key` with an opaque id. The results do not change. |
| S and M **claim text** | Only for CC0, CC BY and CC BY-SA papers, with a per-row source id and licence | Elsewhere the claims are adaptations of third-party abstracts under licences we cannot clear. Not needed to rerun anything. |
| Abstracts, full texts, PDFs | No | Not ours to redistribute. The tiers do not contain them. |
| Rebuild scripts for L from the public OpenAlex snapshot | Yes, as an alternative | Lets anyone regenerate L without trusting our files, at the cost of embedding about 6.8M abstracts. |

In practice, we publish the code, the results and the text-free tiers (S, M and L) with a data README. That
README credits OpenAlex (CC0) and arXiv (CC0 metadata), names the embedding model and its licence, and states
that claims were machine-extracted and are left out. Releasing claim text for openly licensed papers is a
separate, optional step.

## What we published

On 2026-12-22 we prepared the release on [Hugging Face](https://huggingface.co/datasets/jdgomeza/vector-graph-bench)
with `bench/release.py`, following the table above:

- **S, M, Lmini and L, without text.** Claim text, paper titles and our topic labels are dropped, and entities
  get opaque keys (`E<gid>`). Vector files over 1 GB are split into parts, which `bench/fetch.py` joins back.
  Every string column left was checked to hold only ids or short labels (claim kinds, filter names, topic ids).
- **Claim text for openly licensed papers:** 221,201 claims (S: 15,723 from 3,215 arXiv papers; M: 205,478
  from 39,672 papers), each with its source title, DOI, link and licence. The licence comes from arXiv metadata
  for arXiv papers (CC BY 3.0/4.0, CC BY-SA 4.0, CC0, public domain). For other papers it comes from OpenAlex's
  best open-access location, else its primary location (`cc-by`, `cc-by-sa`, `public-domain`). About 28–30% of
  claims qualified in both tiers.
- **Licences we chose:** CC0 1.0 for the tiers, matching OpenAlex. CC BY-SA 4.0 for the claim text, because some
  sources are CC BY-SA and the rest (CC BY, CC0) are compatible with it.
- **Checks:** the L vector parts equal the original file block by block, the joined M file equals the original,
  and a Postgres rerun on the published S gave the same correctness and hybrid recall as our run.

## Sources

- Licence pages fetched on 2026-12-21:
  - [OpenAlex licences](https://help.openalex.org/data/licenses.md)
  - [OpenAlex pricing and reuse](https://help.openalex.org/hc/en-us/articles/24397762024087-Pricing)
  - [OpenAlex work object](https://help.openalex.org/api-entities/works/work-object)
  - [OpenAlex snapshot](https://help.openalex.org/download-all-data/openalex-snapshot)
  - [s3://openalex/LICENSE.txt](https://openalex.s3.amazonaws.com/LICENSE.txt)
  - [arXiv licence help](https://info.arxiv.org/help/license/index.html)
  - [arXiv API terms of use](https://info.arxiv.org/help/api/tou.html)
  - [arXiv bulk data](https://info.arxiv.org/help/bulk_data.html)
  - [Qwen3-Embedding-0.6B model card](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B)
  - [Anthropic Commercial Terms](https://www.anthropic.com/legal/commercial-terms)
  - [CC BY-NC-ND 4.0 legal code](https://creativecommons.org/licenses/by-nc-nd/4.0/legalcode.en)
  - [Directive (EU) 2019/790](https://eur-lex.europa.eu/eli/dir/2019/790/oj)
- Secondary sources:
  - [Kramer 2024](https://bmkramer.github.io/SesameOpenScience_site/thought/202411_open_abstracts)
  - [Tay](https://aarontay.substack.com/p/the-petrol-tank-for-ai-discovery)
  - [Morris et al. 2023](https://arxiv.org/abs/2310.06816)
- Repository:
  - `bench/export.py` and `bench/export_l.py`: tier contents, and the model name in `manifest.json`.
  - `bench/engines/*.py`: which columns the adapters load.
  - `data/bench/{S,M,L}/manifest.json`: counts.
- Transcript phase phase 1: the data inventory, vector sources and model.
