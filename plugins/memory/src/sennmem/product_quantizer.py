"""Sixteen 8-bit product codes per vector, with asymmetric squared-L2 lookup."""
from dataclasses import dataclass

import numpy as np
from scipy.cluster.vq import vq
from scipy.spatial.distance import cdist

PARTS = 16


@dataclass(frozen=True)
class ProductIndex:
    centers: np.ndarray  # subspaces × centroids × subvector dimensions
    codes: np.ndarray    # rows × subspaces, one byte per code

    @classmethod
    def fit(cls, vectors):
        data = np.asarray(vectors, dtype=np.float32)
        if data.ndim != 2 or not len(data) or not data.shape[1] or data.shape[1] % PARTS:
            raise ValueError("PQ16 needs at least one vector with dimension divisible by 16")
        if not np.isfinite(data).all():
            raise ValueError("L1 embeddings must be finite")
        blocks = data.reshape(len(data), PARTS, -1)
        count = min(256, len(data))
        centers = np.empty((PARTS, count, blocks.shape[2]), dtype=np.float32)
        codes = np.empty((len(data), PARTS), dtype=np.uint8)
        if len(data) <= count:
            centers[:] = blocks.transpose(1, 0, 2)
            codes[:] = np.arange(len(data), dtype=np.uint8)[:, None]
            return cls(centers, codes)

        random = np.random.default_rng(16)
        sample = random.choice(len(data), min(len(data), 4096), replace=False)
        for part in range(PARTS):
            training = np.ascontiguousarray(blocks[sample, part])
            means = training[random.choice(len(training), count, replace=False)].copy()
            for _ in range(12):
                groups = vq(training, means, check_finite=False)[0]
                sizes = np.bincount(groups, minlength=count)
                updated = np.zeros_like(means)
                np.add.at(updated, groups, training)
                occupied = sizes > 0
                updated[occupied] /= sizes[occupied, None]
                updated[~occupied] = means[~occupied]
                if np.array_equal(means, updated):
                    break
                means = updated
            centers[part] = means
            # Bound the temporary distance matrix even on large releases.
            for start in range(0, len(data), 4096):
                chunk = blocks[start:start + 4096, part]
                codes[start:start + len(chunk), part] = vq(chunk, means, check_finite=False)[0]
        return cls(centers, codes)

    def distances(self, query):
        query = np.asarray(query, dtype=np.float32)
        if query.shape != (PARTS * self.centers.shape[2],) or not np.isfinite(query).all():
            raise ValueError("Query dimension or values do not match the PQ16 index")
        distances = np.zeros(len(self.codes), dtype=np.float64)
        for part, block in enumerate(query.reshape(PARTS, -1)):
            lookup = cdist(block[None, :], self.centers[part], metric="sqeuclidean")[0]
            distances += lookup[self.codes[:, part]]
        return distances

    def quantize_additions(self, vectors):
        """Assign new rows without moving any centroid used by the published codes."""
        data = np.asarray(vectors, dtype=np.float32)
        if (data.ndim != 2 or data.shape[1] != PARTS * self.centers.shape[2]
                or not np.isfinite(data).all()):
            raise ValueError("New vectors do not match the published PQ16 codebook")
        blocks = data.reshape(len(data), PARTS, self.centers.shape[2])
        centers = self.centers
        # Tiny base releases have unused byte codes. Give new definitions
        # their own representatives until the usual 256 slots are occupied.
        spare = min(256 - centers.shape[1], len(blocks))
        if spare:
            centers = np.concatenate((centers, blocks[:spare].transpose(1, 0, 2)), axis=1)
        codes = np.empty((len(data), PARTS), dtype=np.uint8)
        for part in range(PARTS):
            for start in range(0, len(data), 4096):
                chunk = blocks[start:start + 4096, part]
                codes[start:start + len(chunk), part] = vq(chunk, centers[part], check_finite=False)[0]
        return ProductIndex(centers, codes)
