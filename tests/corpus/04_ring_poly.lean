import Mathlib

theorem corpus_ring_int (x y z : ℤ) :
    (x + y + z) ^ 2 = x ^ 2 + y ^ 2 + z ^ 2 + 2 * x * y + 2 * y * z + 2 * z * x := by
  ring

theorem corpus_ring_rat (a b : ℚ) :
    (a - b) * (a ^ 2 + a * b + b ^ 2) = a ^ 3 - b ^ 3 := by
  ring

theorem corpus_ring_real (x y : ℝ) :
    (x ^ 2 + y ^ 2) * (x ^ 2 - y ^ 2) = x ^ 4 - y ^ 4 := by
  ring
