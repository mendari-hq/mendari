// SPDX-License-Identifier: Apache-2.0

// The third implementation of the log's tree (docs/spec/log.md, section 6): the roots and proofs
// that Go's golang.org/x/mod/sumdb/tlog gives, written as tests/vectors/log/tree-sumdb.json, which
// Mendari's own vectors are held to (notes/plans/e5-log-vectors.md). Throwaway, kept so that the
// file can be made again. No code of Mendari's is read here.
//
// Leaf i's data is the 8 bytes of u64 big-endian i, so its hash, tlog.RecordHash, is
// SHA-256(0x00 || u64 big-endian i). Before a proof is written, it is checked twice: by tlog's own
// checker (CheckRecord, CheckTree) and by the steps of the spec's sections 6.3 and 6.4, written
// out below, which fail if tlog's order of the hashes were not RFC 9162's. The root of each size
// up to 300 is also computed by the recursion of section 6.1. Any disagreement ends the program
// with nothing written.
//
// Made with golang.org/x/mod v0.30.0
// (h1:fDEXFVZ/fmCKProc/yAXXUijritrDzahmwwefnjoPFk=, checked by Go against sum.golang.org) and Go
// 1.25.14, in the official image. From the repository's root:
//
//	docker run --rm -v "$PWD/notes/plans/e5-trials:/trial:ro" \
//	  golang:1.25-alpine@sha256:1ae0735f00daffa3aaf1363a5184c0d2dc55c78e3db4ec70241cdac97bf84b59 \
//	  sh -ec 'mkdir /tmp/check; cd /tmp/check; cp /trial/sumdb_check.go .
//	    { go mod init check; go get golang.org/x/mod@v0.30.0; } >&2; go run .' \
//	  > tests/vectors/log/tree-sumdb.json
package main

import (
	"bufio"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"fmt"
	"os"
	"strings"

	"golang.org/x/mod/sumdb/tlog"
)

// Sizes 1 to small, then these: the edges of two full tiles (512), of 255 full tiles (65,280) and
// of a full tile of tiles (65,536), and two that are no edge.
const small = 300

var larger = []int64{511, 512, 513, 1000, 65279, 65280, 65535, 65536, 65537, 1000003}

func must(err error) {
	if err != nil {
		fmt.Fprintln(os.Stderr, "sumdb_check:", err)
		os.Exit(1)
	}
}

func data(i int64) []byte { return binary.BigEndian.AppendUint64(nil, uint64(i)) }

func node(left, right tlog.Hash) tlog.Hash {
	return sha256.Sum256(append(append([]byte{0x01}, left[:]...), right[:]...))
}

// Section 6.1: the root of leaves lo to hi, hi not included.
func mth(lo, hi int64) tlog.Hash {
	if hi-lo == 1 {
		return sha256.Sum256(append([]byte{0x00}, data(lo)...))
	}
	k := int64(1)
	for 2*k < hi-lo {
		k *= 2
	}
	return node(mth(lo, lo+k), mth(lo+k, hi))
}

// Section 6.3's steps.
func included(i, size int64, path []tlog.Hash, leaf, root tlog.Hash) bool {
	if i >= size {
		return false
	}
	fn, sn, r := i, size-1, leaf
	for _, p := range path {
		if sn == 0 {
			return false
		}
		if fn%2 == 1 || fn == sn {
			r = node(p, r)
			for fn%2 == 0 && fn != 0 {
				fn, sn = fn>>1, sn>>1
			}
		} else {
			r = node(r, p)
		}
		fn, sn = fn>>1, sn>>1
	}
	return sn == 0 && r == root
}

// Section 6.4's steps, for size1 < size2.
func consistent(size1, size2 int64, path []tlog.Hash, root1, root2 tlog.Hash) bool {
	if size1 >= size2 || size1 == 0 || len(path) == 0 {
		return false
	}
	if size1&(size1-1) == 0 {
		path = append([]tlog.Hash{root1}, path...)
	}
	fn, sn := size1-1, size2-1
	for fn%2 == 1 {
		fn, sn = fn>>1, sn>>1
	}
	fr, sr := path[0], path[0]
	for _, c := range path[1:] {
		if sn == 0 {
			return false
		}
		if fn%2 == 1 || fn == sn {
			fr, sr = node(c, fr), node(c, sr)
			for fn%2 == 0 && fn != 0 {
				fn, sn = fn>>1, sn>>1
			}
		} else {
			sr = node(sr, c)
		}
		fn, sn = fn>>1, sn>>1
	}
	return fr == root1 && sr == root2 && sn == 0
}

func listed(path []tlog.Hash) string {
	hashes := make([]string, len(path))
	for n, h := range path {
		hashes[n] = `"` + hex.EncodeToString(h[:]) + `"`
	}
	return "[" + strings.Join(hashes, ", ") + "]"
}

func main() {
	// tlog's store of hashes, in memory, as its StoredHashes lays them out.
	var stored []tlog.Hash
	reader := tlog.HashReaderFunc(func(indexes []int64) ([]tlog.Hash, error) {
		found := make([]tlog.Hash, len(indexes))
		for n, index := range indexes {
			if index >= int64(len(stored)) {
				return nil, fmt.Errorf("no stored hash %d", index)
			}
			found[n] = stored[index]
		}
		return found, nil
	})
	for i := int64(0); i < larger[len(larger)-1]; i++ {
		hashes, err := tlog.StoredHashes(i, data(i), reader)
		must(err)
		stored = append(stored, hashes...)
	}

	var sizes []int64
	for n := int64(1); n <= small; n++ {
		sizes = append(sizes, n)
	}
	sizes = append(sizes, larger...)
	roots := map[int64]tlog.Hash{}
	var rootLines, inclusion, consistency []string
	for _, n := range sizes {
		root, err := tlog.TreeHash(n, reader)
		must(err)
		if n <= small && root != mth(0, n) {
			must(fmt.Errorf("the root of size %d is not section 6.1's", n))
		}
		roots[n] = root
		rootLines = append(rootLines, fmt.Sprintf(`    "%d": "%s"`, n, hex.EncodeToString(root[:])))
	}

	include := func(size, index int64) {
		proof, err := tlog.ProveRecord(size, index, reader)
		must(err)
		leaf := tlog.RecordHash(data(index))
		must(tlog.CheckRecord(proof, size, roots[size], index, leaf))
		if !included(index, size, proof, leaf, roots[size]) {
			must(fmt.Errorf("leaf %d of %d: section 6.3 refuses tlog's proof", index, size))
		}
		inclusion = append(inclusion,
			fmt.Sprintf(`    {"size": %d, "index": %d, "path": %s}`, size, index, listed(proof)))
	}
	for size := int64(1); size <= 17; size++ {
		for index := int64(0); index < size; index++ {
			include(size, index)
		}
	}
	for _, size := range []int64{255, 256, 257, 1000003} {
		for _, index := range []int64{0, size / 2, size - 1} {
			include(size, index)
		}
	}

	extend := func(first, second int64) {
		proof, err := tlog.ProveTree(second, first, reader)
		must(err)
		must(tlog.CheckTree(proof, second, roots[second], first, roots[first]))
		if !consistent(first, second, proof, roots[first], roots[second]) {
			must(fmt.Errorf("%d to %d: section 6.4 refuses tlog's proof", first, second))
		}
		consistency = append(consistency,
			fmt.Sprintf(`    {"first": %d, "second": %d, "path": %s}`, first, second, listed(proof)))
	}
	for second := int64(2); second <= 17; second++ {
		for first := int64(1); first < second; first++ {
			extend(first, second)
		}
	}
	for first := int64(1); first < small; first *= 2 {
		extend(first, small)
	}
	extend(1000, 1000003)

	out := bufio.NewWriter(os.Stdout)
	fmt.Fprintf(out, `{
  "format": "mendari.log-vectors/1",
  "file": "tree-sumdb",
  "leaf_hash_rule": "leaf i's hash is SHA-256(0x00 || u64 big-endian i)",
  "roots": {
%s
  },
  "inclusion": [
%s
  ],
  "consistency": [
%s
  ]
}
`, strings.Join(rootLines, ",\n"), strings.Join(inclusion, ",\n"), strings.Join(consistency, ",\n"))
	must(out.Flush())
	fmt.Fprintf(os.Stderr, "%d roots, %d inclusion and %d consistency proofs, each checked\n",
		len(rootLines), len(inclusion), len(consistency))
}
