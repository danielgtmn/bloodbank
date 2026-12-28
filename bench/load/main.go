// Load generator: the same workloads against Bloodbank (HTTP) and MongoDB (Go driver).
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"math/rand/v2"
	"net/http"
	"os"
	"runtime/debug"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"go.mongodb.org/mongo-driver/v2/bson"
	"go.mongodb.org/mongo-driver/v2/mongo"
	"go.mongodb.org/mongo-driver/v2/mongo/options"
	"go.mongodb.org/mongo-driver/v2/mongo/readconcern"
	"go.mongodb.org/mongo-driver/v2/mongo/writeconcern"
)

const (
	keys    = 1000 // partition keys
	perKey  = 100  // documents per partition key
	hitDocs = 20   // size of a query page
)

type doc map[string]any

// About 350 bytes of JSON, ten indexed values.
func makeDoc(pk string, id string, n int) doc {
	return doc{
		"id": id, "customer": pk, "number": n, "price": float64(n%10000) / 100, "active": n%2 == 0,
		"status": []string{"open", "paid", "sent", "done"}[n%4], "group": fmt.Sprintf("g%d", n%5000),
		"address": doc{"city": fmt.Sprintf("city-%d", n%200), "zip": fmt.Sprintf("%05d", n%100000)},
		"note":    strings.Repeat("lorem ipsum ", 12),
	}
}

func key(i int) string { return fmt.Sprintf("customer-%04d", i) }

type store interface {
	setup() error
	load(pk string, docs []doc) error
	insert(pk, id string, d doc) error
	replace(pk, id string, d doc) error
	get(pk, id string) error
	equal(group string) (int, error)     // all partition keys, 20 matches
	span(pk string, lo int) (int, error) // a range within one partition key
}

type blood struct {
	urls []string // requests go to all servers in turn
	next *atomic.Uint64
	http *http.Client
}

func (b blood) call(method, path string, body any, want int) ([]byte, error) {
	var r io.Reader
	if body != nil {
		raw, err := json.Marshal(body)
		if err != nil {
			return nil, err
		}
		r = bytes.NewReader(raw)
	}
	req, err := http.NewRequest(method, b.urls[b.next.Add(1)%uint64(len(b.urls))]+path, r)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Authorization", "Bearer bench")
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := b.http.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		return nil, err
	}
	if resp.StatusCode != want {
		return nil, fmt.Errorf("%s %s: %d %s", method, path, resp.StatusCode, raw)
	}
	return raw, nil
}

func (b blood) do(method, path string, body any, want int) error {
	_, err := b.call(method, path, body, want)
	return err
}

func (b blood) setup() error {
	return b.do("POST", "/collections", doc{"name": "orders", "partition_key": "customer"}, 201)
}
func (b blood) load(pk string, docs []doc) error {
	ops := make([]doc, len(docs))
	for i, d := range docs {
		ops[i] = doc{"op": "create", "document": d}
	}
	return b.do("POST", "/collections/orders/batch", doc{"partition_key": pk, "operations": ops}, 200)
}
func (b blood) insert(pk, id string, d doc) error {
	return b.do("POST", "/collections/orders/docs", d, 201)
}
func (b blood) replace(pk, id string, d doc) error {
	return b.do("PUT", "/collections/orders/docs/"+id, d, 200)
}
func (b blood) get(pk, id string) error {
	return b.do("GET", "/collections/orders/docs/"+id+"?pk="+pk, nil, 200)
}
func (b blood) query(q doc) (int, error) {
	raw, err := b.call("POST", "/collections/orders/query", q, 200)
	return bytes.Count(raw, []byte(`"_etag":`)), err
}
func (b blood) equal(group string) (int, error) {
	return b.query(doc{"filter": []doc{{"path": "group", "op": "=", "value": group}}, "limit": hitDocs})
}
func (b blood) span(pk string, lo int) (int, error) {
	return b.query(doc{"partition_key": pk, "limit": hitDocs, "filter": []doc{
		{"path": "number", "op": ">=", "value": lo}, {"path": "number", "op": "<", "value": lo + hitDocs}}})
}

type mongodb struct {
	c        *mongo.Collection
	wildcard bool
}

var ctx = context.Background()

func (m mongodb) setup() error {
	// Matches partition key and id; the query within a partition key uses the second index.
	models := []mongo.IndexModel{
		{Keys: bson.D{{Key: "customer", Value: 1}, {Key: "id", Value: 1}}, Options: options.Index().SetUnique(true)},
	}
	if m.wildcard {
		models = append(models, mongo.IndexModel{Keys: bson.D{{Key: "$**", Value: 1}}})
	} else {
		models = append(models, mongo.IndexModel{Keys: bson.D{{Key: "group", Value: 1}}}, mongo.IndexModel{Keys: bson.D{{Key: "number", Value: 1}}})
	}
	_, err := m.c.Indexes().CreateMany(ctx, models)
	return err
}
func (m mongodb) load(pk string, docs []doc) error {
	_, err := m.c.InsertMany(ctx, docs)
	return err
}
func (m mongodb) insert(pk, id string, d doc) error {
	_, err := m.c.InsertOne(ctx, d)
	return err
}
func where(pk, id string) bson.D { return bson.D{{Key: "customer", Value: pk}, {Key: "id", Value: id}} }
func (m mongodb) replace(pk, id string, d doc) error {
	r, err := m.c.ReplaceOne(ctx, where(pk, id), d)
	if err == nil && r.MatchedCount != 1 {
		return fmt.Errorf("not found: %s/%s", pk, id)
	}
	return err
}
func (m mongodb) get(pk, id string) error {
	return m.c.FindOne(ctx, where(pk, id)).Err()
}
func (m mongodb) find(filter bson.D) (int, error) {
	cur, err := m.c.Find(ctx, filter, options.Find().SetLimit(hitDocs))
	if err != nil {
		return 0, err
	}
	var out []bson.Raw
	err = cur.All(ctx, &out)
	return len(out), err
}
func (m mongodb) equal(group string) (int, error) {
	return m.find(bson.D{{Key: "group", Value: group}})
}
func (m mongodb) span(pk string, lo int) (int, error) {
	return m.find(bson.D{{Key: "customer", Value: pk}, {Key: "number", Value: bson.D{{Key: "$gte", Value: lo}, {Key: "$lt", Value: lo + hitDocs}}}})
}

func fatal(err error) {
	if err != nil {
		fmt.Fprintln(os.Stderr, "error:", err)
		os.Exit(1)
	}
}

func main() {
	target := flag.String("target", "blood", "blood, mongo, mongo-wildcard, blood-cluster, mongo-cluster or mongo-cluster-strict")
	addr := flag.String("addr", "", "address of the database")
	seconds := flag.Float64("seconds", 2, "duration of each measurement")
	only := flag.String("only", "", "only these workloads, separated by commas")
	flag.Parse()
	// Otherwise the garbage collection of the client would be measured too. It slowed MongoDB queries
	// down to a fifth. For the same reason responses are only counted, not decoded.
	debug.SetGCPercent(-1)
	debug.SetMemoryLimit(3 << 30)

	var s store
	cluster := strings.Contains(*target, "-cluster")
	if strings.HasPrefix(*target, "blood") {
		var urls []string
		for _, a := range strings.Split(*addr, ",") {
			urls = append(urls, "http://"+a)
		}
		s = blood{urls, new(atomic.Uint64), &http.Client{Timeout: 20 * time.Second, Transport: &http.Transport{MaxIdleConnsPerHost: 256}}}
	} else {
		journal := true
		wc := &writeconcern.WriteConcern{W: 1, Journal: &journal}
		if cluster {
			wc.W = "majority"
		}
		client, err := mongo.Connect(options.Client().ApplyURI("mongodb://" + *addr).SetWriteConcern(wc).SetMaxPoolSize(256))
		fatal(err)
		opts := options.Collection()
		if strings.HasSuffix(*target, "-strict") {
			// Like a strong read in Bloodbank: a majority confirms that the primary is still in charge. MongoDB
			// only guarantees the result for reads of a single document.
			opts.SetReadConcern(readconcern.Linearizable())
		}
		s = mongodb{client.Database("bench").Collection("orders", opts), *target != "mongo"}
	}
	var err error
	for range 100 {
		if err = s.setup(); err == nil {
			break
		}
		time.Sleep(100 * time.Millisecond)
	}
	fatal(err)

	begin := time.Now()
	parallel(16, func(w int) {
		for k := w; k < keys; k += 16 {
			docs := make([]doc, perKey)
			for i := range docs {
				docs[i] = makeDoc(key(k), fmt.Sprintf("d%d", i), k*perKey+i)
			}
			fatal(s.load(key(k), docs))
		}
	})
	fmt.Printf("%s,load,16,%.0f,0,0\n", *target, keys*perKey/time.Since(begin).Seconds())

	random := func() (int, int) { return rand.IntN(keys), rand.IntN(perKey) }
	works := []struct {
		name string
		run  func(w, n int) error
	}{
		{"read", func(w, n int) error { k, i := random(); return s.get(key(k), fmt.Sprintf("d%d", i)) }},
		{"query_equal", func(w, n int) error {
			got, err := s.equal(fmt.Sprintf("g%d", rand.IntN(5000)))
			if err == nil && got != hitDocs {
				err = fmt.Errorf("%d matches instead of %d", got, hitDocs)
			}
			return err
		}},
		{"query_range", func(w, n int) error {
			k, i := rand.IntN(keys), rand.IntN(perKey-hitDocs)
			got, err := s.span(key(k), k*perKey+i)
			if err == nil && got != hitDocs {
				err = fmt.Errorf("%d matches instead of %d", got, hitDocs)
			}
			return err
		}},
		{"update", func(w, n int) error {
			k, i := random()
			// Same number and group, so that the queries still have 20 matches.
			d := makeDoc(key(k), fmt.Sprintf("d%d", i), k*perKey+i)
			d["price"] = rand.Float64() * 100
			d["status"] = "changed"
			return s.replace(key(k), fmt.Sprintf("d%d", i), d)
		}},
		{"insert", func(w, n int) error {
			id := fmt.Sprintf("n%d-%d-%d", time.Now().UnixNano(), w, n)
			k := rand.IntN(keys)
			return s.insert(key(k), id, makeDoc(key(k), id, 1_000_000+rand.IntN(1_000_000)))
		}},
	}
	for _, work := range works {
		if *only != "" && !strings.Contains(","+*only+",", ","+work.name+",") {
			continue
		}
		for _, clients := range []int{1, 64} {
			var mu sync.Mutex
			var all []time.Duration
			end := time.Now().Add(time.Duration(*seconds * float64(time.Second)))
			start := time.Now()
			parallel(clients, func(w int) {
				var mine []time.Duration
				for n := 0; time.Now().Before(end); n++ {
					t := time.Now()
					fatal(work.run(w, n))
					mine = append(mine, time.Since(t))
				}
				mu.Lock()
				all = append(all, mine...)
				mu.Unlock()
			})
			took := time.Since(start).Seconds()
			sort.Slice(all, func(a, b int) bool { return all[a] < all[b] })
			ms := func(q float64) float64 { return float64(all[int(q*float64(len(all)-1))].Microseconds()) / 1000 }
			fmt.Printf("%s,%s,%d,%.0f,%.2f,%.2f\n", *target, work.name, clients, float64(len(all))/took, ms(0.5), ms(0.99))
		}
	}
}

func parallel(n int, f func(int)) {
	var wg sync.WaitGroup
	for w := range n {
		wg.Go(func() { f(w) })
	}
	wg.Wait()
}
