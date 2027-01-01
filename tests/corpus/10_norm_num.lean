import Mathlib

theorem corpus_norm_num_arith : ((17 : ℚ) / 3) * (6 / 34) + 1 / 2 = 3 / 2 := by
  norm_num

theorem corpus_norm_num_prime : Nat.Prime 101 := by
  norm_num

theorem corpus_norm_num_pow : (2 : ℤ) ^ 20 = 1048576 := by
  norm_num
