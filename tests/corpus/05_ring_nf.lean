import Mathlib

theorem corpus_ring_nf (R : Type*) [CommRing R] (a b : R) :
    (a + b) ^ 4 - (a - b) ^ 4 = 8 * a ^ 3 * b + 8 * a * b ^ 3 := by
  ring
