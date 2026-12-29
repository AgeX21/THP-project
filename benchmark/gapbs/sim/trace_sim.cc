// trace_sim.cc - replay the memory accesses of GAPBS BFS or PR through ideal LRU
// caches at 4 KB and 2 MB granularity, to tell what the access pattern alone
// costs under a memory limit (no kernel involved).
//
// The kernels are single-threaded copies of suite/src/bfs.cc (DOBFS) and
// suite/src/pr.cc (PageRankPullGS) on the same graph (-u 25) with the same
// sources; every load/store of a graph or per-trial array is a hook.
//
// Output (prefix = argv[2]):
//   <prefix>_misses.csv   per trial and memory limit: bytes an ideal LRU would read
//                         at 4 KB and at 2 MB granularity (exact stack distances)
//   <prefix>_density.csv  4 KB pages touched / written per 2 MB region:
//                         per trial (lru=trial), and per residency of an LRU of
//                         2 MB regions sized to a limit (lru=<pct>), warm trials only
//   <prefix>_predict.csv  per residency: touched-pages bin of this residency vs the
//                         previous residency of the same region (is density stable?)
//
// Build: see sim/run_sim.sh.  Usage: trace_sim bfs|pr <prefix> -u 25 -n 16
// Env: PR_MAX_ITERS (default 20), FOOTPRINT_BYTES (default 5153960756, the
// campaign's 100% limit).

#include <algorithm>
#include <bitset>
#include <cinttypes>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <functional>
#include <iostream>
#include <random>
#include <string>
#include <vector>
#include <sys/time.h>

#include "benchmark.h"
#include "builder.h"
#include "command_line.h"
#include "graph.h"
#include "pvector.h"

using namespace std;

// CSRGraph keeps its arrays private: read them through a mirror of its layout
// (graph.h: directed_, num_nodes_, num_edges_, out_index_, out_neighbors_, ...).
struct GraphLayout { bool directed_; int64_t num_nodes_, num_edges_; NodeID **out_index_; NodeID *out_neighbors_; };
static NodeID **graph_index(const Graph &g) { return reinterpret_cast<const GraphLayout *>(&g)->out_index_; }
static NodeID *graph_neighbors(const Graph &g) { return reinterpret_cast<const GraphLayout *>(&g)->out_neighbors_; }

// Same allocations as Queue(n) and Bits(n), with public members.
struct Queue {
  NodeID *shared; size_t shared_in = 0, shared_out_start = 0, shared_out_end = 0;
  explicit Queue(size_t n) : shared(new NodeID[n]) {}
  ~Queue() { delete[] shared; }
  void push_back(NodeID v) { shared[shared_in++] = v; }
  bool empty() const { return shared_out_start == shared_out_end; }
  void slide_window() { shared_out_start = shared_out_end; shared_out_end = shared_in; }
  size_t size() const { return shared_out_end - shared_out_start; }
};
struct Bits {
  uint64_t *start_, *end_;
  explicit Bits(size_t n) { size_t w = (n + 63) / 64; start_ = new uint64_t[w]; end_ = start_ + w; }
  ~Bits() { delete[] start_; }
  static uint64_t word_offset(size_t n) { return n / 64; }
  bool get_bit(size_t p) const { return start_[p / 64] & (1ULL << (p % 64)); }
  void set_bit(size_t p) { start_[p / 64] |= (1ULL << (p % 64)); }
  void swap(Bits &o) { std::swap(start_, o.start_); std::swap(end_, o.end_); }
};

static const int NKIND = 5;
static const char *KIND[NKIND] = {"index", "neighbors", "parent_or_scores", "queue_or_contrib", "bitmap"};
static const int K = 64;          // exact MRU window in front of the Fenwick stack
static const int NPCT = 10;       // limits 10..100 %

static double now_s() { timeval tv; gettimeofday(&tv, nullptr); return tv.tv_sec + tv.tv_usec * 1e-6; }

struct Fenwick {
  vector<int32_t> t; int64_t n = 0;
  void init(int64_t n_) { n = n_; t.assign(n + 1, 0); }
  void add(int64_t i, int v) { for (++i; i <= n; i += i & -i) t[i] += v; }
  int64_t prefix(int64_t i) const { int64_t s = 0; for (++i; i > 0; i -= i & -i) s += t[i]; return s; }
};

// Exact LRU stack distances (Mattson): one pass gives the misses of every cache size.
struct StackSim {
  enum : int64_t { NONE = -1, INWIN = -2 };
  vector<int64_t> slot;           // per id: Fenwick slot, NONE, or INWIN
  vector<int32_t> slot2id;
  Fenwick bit;
  int64_t next = 0, cap = 0, live = 0;
  int32_t win[K]; int nwin = 0;   // win[0] = MRU
  vector<uint64_t> hist;          // hist[d]: re-references at stack distance d
  uint64_t cold_read = 0, cold_zero = 0, refs = 0;

  void init(int64_t capacity) { cap = capacity; bit.init(cap); slot2id.assign(cap, -1); }
  void ensure(int64_t nid) {
    if ((int64_t)slot.size() < nid) slot.resize(nid, NONE);
    if ((int64_t)hist.size() < nid + K + 1) hist.resize(nid + K + 1, 0);
  }
  void compact() {
    int64_t j = 0;
    for (int64_t s = 0; s < next; s++) {
      int32_t id = slot2id[s];
      if (id >= 0 && slot[id] == s) { slot2id[j] = id; slot[id] = j; j++; }
    }
    for (int64_t s = j; s < cap; s++) slot2id[s] = -1;
    next = j; live = j;
    fill(bit.t.begin(), bit.t.end(), 0);
    for (int64_t i = 1; i <= bit.n; i++) {
      if (i - 1 < j) bit.t[i] += 1;
      int64_t p = i + (i & -i);
      if (p <= bit.n) bit.t[p] += bit.t[i];
    }
    if (next >= cap) { fprintf(stderr, "stack capacity too small\n"); exit(1); }
  }
  void commit(int32_t id) {
    if (next == cap) compact();
    slot[id] = next; slot2id[next] = id; bit.add(next, 1); next++; live++;
  }
  void access(int32_t id, bool graph) {
    refs++;
    int64_t st = slot[id];
    if (st == INWIN) {
      int i = 0; while (win[i] != id) i++;
      hist[i]++;
      memmove(win + 1, win, i * sizeof(int32_t)); win[0] = id;
      return;
    }
    if (st >= 0) {
      int64_t after = live - bit.prefix(st);      // committed pages used after this one
      hist[nwin + after]++;                       // window pages are all more recent
      bit.add(st, -1); slot2id[st] = -1; live--;
    } else if (graph) {
      cold_read++;                                // graph: swapped out at the start
    } else {
      cold_zero++;                                // new allocation: zero-fill, no read
    }
    if (nwin == K) { int32_t b = win[K - 1]; nwin--; commit(b); }
    memmove(win + 1, win, nwin * sizeof(int32_t)); win[0] = id; nwin++;
    slot[id] = INWIN;
  }
  void remove(int32_t id) {
    int64_t st = slot[id];
    if (st == INWIN) {
      int i = 0; while (win[i] != id) i++;
      memmove(win + i, win + i + 1, (nwin - i - 1) * sizeof(int32_t)); nwin--;
    } else if (st >= 0) {
      bit.add(st, -1); slot2id[st] = -1; live--;
    }
    slot[id] = NONE;
  }
  // re-references at distance >= m (misses of an LRU holding m units), cold reads excluded
  uint64_t far(int64_t m) const { uint64_t s = 0; for (size_t d = m; d < hist.size(); d++) s += hist[d]; return s; }
};

static int bin_of(int n) { int b = 0; while ((1 << (b + 1)) <= n && b < 9) b++; return n == 0 ? 0 : b; }  // 1->0,2-3->1,...,512->9

// LRU of 2 MB regions with a fixed capacity: what each residency touched at 4 KB.
struct RegionLRU {
  int64_t capR;                    // < 0: unbounded (per-trial density)
  vector<int32_t> prv, nxt; vector<char> res; vector<int16_t> prev_cnt;
  vector<bitset<512>> touched, written;
  int32_t head = -1, tail = -1; int64_t n = 0;
  bool record = false;
  vector<int8_t> kind;             // per region: which array (KIND)
  vector<vector<uint64_t>> h_t, h_w;  // [kind][0..512]
  uint64_t pred[NKIND][10][10] = {{{0}}};   // [kind][prev residency bin][this residency bin]
  uint64_t misses = 0;

  explicit RegionLRU(int64_t c) : capR(c), h_t(NKIND, vector<uint64_t>(513, 0)), h_w(NKIND, vector<uint64_t>(513, 0)) {}
  void ensure(int64_t nid) {
    if ((int64_t)res.size() >= nid) return;
    prv.resize(nid, -1); nxt.resize(nid, -1); res.resize(nid, 0); prev_cnt.resize(nid, -1); kind.resize(nid, 0);
    touched.resize(nid); written.resize(nid);
  }
  void unlink(int32_t id) {
    if (prv[id] >= 0) nxt[prv[id]] = nxt[id]; else head = nxt[id];
    if (nxt[id] >= 0) prv[nxt[id]] = prv[id]; else tail = prv[id];
  }
  void push_front(int32_t id) {
    prv[id] = -1; nxt[id] = head;
    if (head >= 0) prv[head] = id;
    head = id;
    if (tail < 0) tail = id;
  }
  void note(int32_t id) {
    int t = touched[id].count(), w = written[id].count();
    if (record) {
      int k = kind[id];
      h_t[k][t]++; h_w[k][w]++;
      if (prev_cnt[id] >= 0) pred[k][bin_of(prev_cnt[id])][bin_of(t)]++;
    }
    prev_cnt[id] = t;
  }
  void evict(int32_t id) { note(id); unlink(id); res[id] = 0; n--; }
  void access(int32_t rid, int sub, bool w) {
    if (!res[rid]) {
      misses++;
      if (capR >= 0 && n >= capR) evict(tail);
      res[rid] = 1; n++; push_front(rid); touched[rid].reset(); written[rid].reset();
    } else if (head != rid) {
      unlink(rid); push_front(rid);
    }
    touched[rid].set(sub);
    if (w) written[rid].set(sub);
  }
  // freed memory: the residency ends here (counted, as the region is gone)
  void remove(int32_t rid) { if (res[rid]) { note(rid); unlink(rid); res[rid] = 0; n--; } }
  void end_trial() {               // unbounded: one "residency" per trial
    if (capR >= 0) return;
    for (int32_t id = head; id >= 0; id = nxt[id]) { note(id); touched[id].reset(); written[id].reset(); }
  }
};

// ---------------------------------------------------------------- simulator state

struct Arr { uintptr_t lo = 0, hi = 0; int64_t base4 = 0, base2 = 0; bool graph = false; int kind = 0; };
struct Stream { int64_t k4 = -1, k2 = -1; bool w4 = false; };

static StackSim S4, S2;
static vector<RegionLRU> R;        // [0] per trial, then one per density limit
static const int DENS_PCT[] = {90, 50, 10};
static int64_t next4 = 0, next2 = 0;
static int64_t FOOT = 5153960756LL;

static void ensure_all() {
  S4.ensure(next4); S2.ensure(next2);
  for (auto &r : R) r.ensure(next2);
}

static Arr reg(const void *p, size_t bytes, bool graph, int kind) {
  Arr a; a.lo = (uintptr_t)p; a.hi = a.lo + bytes; a.graph = graph; a.kind = kind;
  a.base4 = next4 - (int64_t)(a.lo >> 12); next4 += (int64_t)((a.hi - 1) >> 12) - (int64_t)(a.lo >> 12) + 1;
  a.base2 = next2 - (int64_t)(a.lo >> 21); next2 += (int64_t)((a.hi - 1) >> 21) - (int64_t)(a.lo >> 21) + 1;
  ensure_all();
  for (uintptr_t k = a.lo >> 21; k <= (a.hi - 1) >> 21; k++)
    for (auto &r : R) r.kind[a.base2 + k] = (int8_t)kind;
  return a;
}

static void unreg(const Arr &a) {        // memory freed: it leaves every cache
  for (uintptr_t k = a.lo >> 12; k <= (a.hi - 1) >> 12; k++) S4.remove((int32_t)(a.base4 + k));
  for (uintptr_t k = a.lo >> 21; k <= (a.hi - 1) >> 21; k++) {
    int32_t id = (int32_t)(a.base2 + k);
    S2.remove(id);
    for (auto &r : R) r.remove(id);
  }
}

static inline void T(Stream &s, const Arr &a, const void *p, bool w = false) {
  uintptr_t x = (uintptr_t)p;
  int64_t k4 = x >> 12, k2 = x >> 21;
  if (k4 == s.k4 && (!w || s.w4)) return;            // same page as this stream's last access
  s.k4 = k4; s.w4 = w;
  S4.access((int32_t)(a.base4 + k4), a.graph);
  int32_t rid = (int32_t)(a.base2 + k2);
  int sub = (int)(k4 & 511);
  for (auto &r : R) r.access(rid, sub, w);
  if (k2 != s.k2) { s.k2 = k2; S2.access(rid, a.graph); }
}

// ---------------------------------------------------------------- BFS (copy of bfs.cc, serial)

static Arr aIdx, aNbr;
static Stream sP, sPw, sP2, sI, sN, sF, sNx, sQr, sQw, sB, sBw, sPi, sIi;

static int64_t BUStepT(const Graph &g, pvector<NodeID> &parent, const Arr &aP,
                       Bits &front, const Arr &aF, Bits &next, const Arr &aN) {
  int64_t awake_count = 0;
  for (uint64_t *w = next.start_; w < next.end_; w++) { T(sBw, aN, w, true); *w = 0; }
  NodeID **idx = graph_index(g);
  for (NodeID u = 0; u < g.num_nodes(); u++) {
    T(sP, aP, &parent[u]);
    if (parent[u] < 0) {
      T(sI, aIdx, &idx[u]); T(sI, aIdx, &idx[u + 1]);
      for (NodeID *p = idx[u]; p < idx[u + 1]; p++) {
        T(sN, aNbr, p);
        NodeID v = *p;
        T(sF, aF, &front.start_[Bits::word_offset(v)]);
        if (front.get_bit(v)) {
          parent[u] = v; T(sP, aP, &parent[u], true);
          awake_count++;
          T(sNx, aN, &next.start_[Bits::word_offset(u)], true);
          next.set_bit(u);
          break;
        }
      }
    }
  }
  return awake_count;
}

static int64_t TDStepT(const Graph &g, pvector<NodeID> &parent, const Arr &aP,
                       Queue &queue, const Arr &aQ) {
  int64_t scout_count = 0;
  NodeID **idx = graph_index(g);
  for (size_t q = queue.shared_out_start; q < queue.shared_out_end; q++) {
    T(sQr, aQ, &queue.shared[q]);
    NodeID u = queue.shared[q];
    T(sI, aIdx, &idx[u]); T(sI, aIdx, &idx[u + 1]);
    for (NodeID *p = idx[u]; p < idx[u + 1]; p++) {
      T(sN, aNbr, p);
      NodeID v = *p;
      T(sP2, aP, &parent[v]);
      NodeID curr_val = parent[v];
      if (curr_val < 0) {
        parent[v] = u; T(sP2, aP, &parent[v], true);
        T(sQw, aQ, &queue.shared[queue.shared_in], true);
        queue.push_back(v);
        scout_count += -curr_val;
      }
    }
  }
  return scout_count;
}

static void QueueToBitmapT(const Queue &queue, const Arr &aQ, Bits &bm, const Arr &aB) {
  for (size_t q = queue.shared_out_start; q < queue.shared_out_end; q++) {
    T(sQr, aQ, &queue.shared[q]);
    NodeID u = queue.shared[q];
    T(sBw, aB, &bm.start_[Bits::word_offset(u)], true);
    bm.set_bit(u);
  }
}

static void BitmapToQueueT(const Graph &g, const Bits &bm, const Arr &aB,
                           Queue &queue, const Arr &aQ) {
  for (NodeID n = 0; n < g.num_nodes(); n++) {
    T(sB, aB, &bm.start_[Bits::word_offset(n)]);
    if (bm.get_bit(n)) { T(sQw, aQ, &queue.shared[queue.shared_in], true); queue.push_back(n); }
  }
  queue.slide_window();
}

static void DOBFST(const Graph &g, NodeID source, int alpha = 15, int beta = 18) {
  NodeID **idx = graph_index(g);
  pvector<NodeID> parent(g.num_nodes());
  Arr aP = reg(parent.data(), g.num_nodes() * sizeof(NodeID), false, 2);
  for (NodeID n = 0; n < g.num_nodes(); n++) {
    T(sIi, aIdx, &idx[n]); T(sIi, aIdx, &idx[n + 1]);
    parent[n] = g.out_degree(n) != 0 ? -g.out_degree(n) : -1;
    T(sPi, aP, &parent[n], true);
  }
  parent[source] = source; T(sPw, aP, &parent[source], true);
  {
    Queue queue(g.num_nodes());
    Arr aQ = reg(queue.shared, g.num_nodes() * sizeof(NodeID), false, 3);
    T(sQw, aQ, &queue.shared[queue.shared_in], true);
    queue.push_back(source);
    queue.slide_window();
    Bits curr(g.num_nodes());
    Arr aC = reg(curr.start_, (curr.end_ - curr.start_) * sizeof(uint64_t), false, 4);
    for (uint64_t *w = curr.start_; w < curr.end_; w++) { T(sBw, aC, w, true); *w = 0; }
    Bits front(g.num_nodes());
    Arr aF = reg(front.start_, (front.end_ - front.start_) * sizeof(uint64_t), false, 4);
    for (uint64_t *w = front.start_; w < front.end_; w++) { T(sBw, aF, w, true); *w = 0; }
    int64_t edges_to_check = g.num_edges_directed();
    int64_t scout_count = g.out_degree(source);
    while (!queue.empty()) {
      if (scout_count > edges_to_check / alpha) {
        int64_t awake_count, old_awake_count;
        QueueToBitmapT(queue, aQ, front, aF);
        awake_count = queue.size();
        queue.slide_window();
        do {
          old_awake_count = awake_count;
          awake_count = BUStepT(g, parent, aP, front, aF, curr, aC);
          front.swap(curr); swap(aF, aC);
        } while ((awake_count >= old_awake_count) || (awake_count > g.num_nodes() / beta));
        BitmapToQueueT(g, front, aF, queue, aQ);
        scout_count = 1;
      } else {
        edges_to_check -= scout_count;
        scout_count = TDStepT(g, parent, aP, queue, aQ);
        queue.slide_window();
      }
    }
    for (NodeID n = 0; n < g.num_nodes(); n++) {
      T(sP, aP, &parent[n]);
      if (parent[n] < -1) { parent[n] = -1; T(sP, aP, &parent[n], true); }
    }
    unreg(aQ); unreg(aC); unreg(aF);           // freed when DOBFS returns
  }
  unreg(aP);                                    // the result is freed after the trial
}

// ---------------------------------------------------------------- PR (copy of pr.cc, serial)

static Stream sS, sCr, sCw;
static int PRT(const Graph &g, int max_iters, double epsilon) {
  typedef float ScoreT;
  const float kDamp = 0.85;
  NodeID **idx = graph_index(g);
  const ScoreT init_score = 1.0f / g.num_nodes();
  const ScoreT base_score = (1.0f - kDamp) / g.num_nodes();
  pvector<ScoreT> scores(g.num_nodes());
  Arr aS = reg(scores.data(), g.num_nodes() * sizeof(ScoreT), false, 2);
  for (NodeID n = 0; n < g.num_nodes(); n++) { scores[n] = init_score; T(sS, aS, &scores[n], true); }
  int iters = 0;
  {
    pvector<ScoreT> contrib(g.num_nodes());
    Arr aC = reg(contrib.data(), g.num_nodes() * sizeof(ScoreT), false, 3);
    for (NodeID n = 0; n < g.num_nodes(); n++) {
      T(sIi, aIdx, &idx[n]); T(sIi, aIdx, &idx[n + 1]);
      contrib[n] = init_score / g.out_degree(n);
      T(sCw, aC, &contrib[n], true);
    }
    for (int iter = 0; iter < max_iters; iter++) {
      double error = 0;
      for (NodeID u = 0; u < g.num_nodes(); u++) {
        ScoreT incoming_total = 0;
        T(sI, aIdx, &idx[u]); T(sI, aIdx, &idx[u + 1]);
        for (NodeID *p = idx[u]; p < idx[u + 1]; p++) {
          T(sN, aNbr, p);
          NodeID v = *p;
          T(sCr, aC, &contrib[v]);
          incoming_total += contrib[v];
        }
        T(sS, aS, &scores[u]);
        ScoreT old_score = scores[u];
        scores[u] = base_score + kDamp * incoming_total;
        T(sS, aS, &scores[u], true);
        error += fabs(scores[u] - old_score);
        contrib[u] = scores[u] / g.out_degree(u);
        T(sCw, aC, &contrib[u], true);
      }
      iters = iter + 1;
      if (error < epsilon) break;
    }
    unreg(aC);
  }
  unreg(aS);
  return iters;
}

// ---------------------------------------------------------------- main

int main(int argc, char *argv[]) {
  if (argc < 3) { fprintf(stderr, "usage: %s bfs|pr <prefix> -u 25 -n 16\n", argv[0]); return 1; }
  string wl = argv[1], prefix = argv[2];
  CLApp cli(argc - 2, argv + 2, "trace_sim");
  if (!cli.ParseArgs()) return 1;
  if (getenv("FOOTPRINT_BYTES")) FOOT = atoll(getenv("FOOTPRINT_BYTES"));
  int pr_iters = getenv("PR_MAX_ITERS") ? atoi(getenv("PR_MAX_ITERS")) : 20;

  Builder b(cli);
  Graph g = b.MakeGraph();
  g.PrintStats();

  S4.init(1LL << 23); S2.init(1LL << 16);
  R.emplace_back(-1);
  for (int p : DENS_PCT) R.emplace_back((int64_t)(FOOT / 100 * p) >> 21);
  aIdx = reg(graph_index(g), (g.num_nodes() + 1) * sizeof(NodeID *), true, 0);
  aNbr = reg(graph_neighbors(g), (graph_index(g)[g.num_nodes()] - graph_neighbors(g)) * sizeof(NodeID), true, 1);
  if (g.out_neigh(0).begin() != graph_index(g)[0] || graph_neighbors(g) != graph_index(g)[0]) { fprintf(stderr, "graph layout mirror is wrong\n"); return 1; }
  fprintf(stderr, "graph: index %.2f GB, neighbors %.2f GB\n", (aIdx.hi - aIdx.lo) / 1e9, (aNbr.hi - aNbr.lo) / 1e9);

  FILE *fm = fopen((prefix + "_misses.csv").c_str(), "w");
  fprintf(fm, "workload,trial,pct,limit_bytes,read_4k_bytes,read_2m_bytes,cold_4k_bytes,cold_2m_bytes,"
              "refs_4k,refs_2m,touched_4k_bytes,iters,sim_s\n");
  SourcePicker<Graph> sp(g);
  uint64_t prev_far4[NPCT], prev_far2[NPCT];
  for (int i = 0; i < NPCT; i++) prev_far4[i] = prev_far2[i] = 0;
  for (int t = 1; t <= cli.num_trials(); t++) {
    for (auto &r : R) r.record = (t >= 2);
    uint64_t c4 = S4.cold_read, c2 = S2.cold_read, r4 = S4.refs, r2 = S2.refs;
    uint64_t ht0 = 0; for (int a = 0; a < NKIND; a++) for (int k = 0; k <= 512; k++) ht0 += R[0].h_t[a][k] * k;
    double t0 = now_s();
    int iters = 0;
    if (wl == "bfs") DOBFST(g, sp.PickNext());
    else iters = PRT(g, pr_iters, 1e-4);
    R[0].end_trial();
    uint64_t ht1 = 0; for (int a = 0; a < NKIND; a++) for (int k = 0; k <= 512; k++) ht1 += R[0].h_t[a][k] * k;
    double dt = now_s() - t0;
    for (int i = 0; i < NPCT; i++) {
      int pct = 10 * (i + 1);
      int64_t lim = FOOT / 100 * pct;
      uint64_t f4 = S4.far(lim >> 12), f2 = S2.far(lim >> 21);
      uint64_t m4 = f4 - prev_far4[i] + (S4.cold_read - c4), m2 = f2 - prev_far2[i] + (S2.cold_read - c2);
      prev_far4[i] = f4; prev_far2[i] = f2;
      fprintf(fm, "%s,%d,%d,%" PRId64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%d,%.1f\n",
              wl.c_str(), t, pct, lim, m4 << 12, m2 << 21, (S4.cold_read - c4) << 12, (S2.cold_read - c2) << 21,
              S4.refs - r4, S2.refs - r2, t >= 2 ? (ht1 - ht0) << 12 : 0, iters, dt);
    }
    fflush(fm);
    fprintf(stderr, "trial %d done in %.0f s (refs 4k %" PRIu64 ", 2m %" PRIu64 ", iters %d)\n",
            t, dt, S4.refs - r4, S2.refs - r2, iters);
  }
  fclose(fm);

  FILE *fd = fopen((prefix + "_density.csv").c_str(), "w");
  fprintf(fd, "workload,lru,array,pages_4k,residencies_touched,residencies_written\n");
  for (size_t i = 0; i < R.size(); i++) {
    string name = i == 0 ? "trial" : to_string(DENS_PCT[i - 1]);
    for (int a = 0; a < NKIND; a++)
      for (int k = 0; k <= 512; k++)
        if (R[i].h_t[a][k] || R[i].h_w[a][k])
          fprintf(fd, "%s,%s,%s,%d,%" PRIu64 ",%" PRIu64 "\n", wl.c_str(), name.c_str(), KIND[a], k, R[i].h_t[a][k], R[i].h_w[a][k]);
  }
  fclose(fd);
  FILE *fp = fopen((prefix + "_predict.csv").c_str(), "w");
  fprintf(fp, "workload,lru,array,prev_bin,this_bin,count\n");
  for (size_t i = 0; i < R.size(); i++) {
    string name = i == 0 ? "trial" : to_string(DENS_PCT[i - 1]);
    for (int k = 0; k < NKIND; k++)
      for (int a = 0; a < 10; a++)
        for (int c = 0; c < 10; c++)
          if (R[i].pred[k][a][c])
            fprintf(fp, "%s,%s,%s,%d,%d,%" PRIu64 "\n", wl.c_str(), name.c_str(), KIND[k], a, c, R[i].pred[k][a][c]);
  }
  fclose(fp);
  return 0;
}
