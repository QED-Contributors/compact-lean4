module
public import Mathlib

public theorem corpus_mod_ring (x y : ℤ) : (x + y) ^ 2 = x ^ 2 + 2 * x * y + y ^ 2 := by
  ring

public theorem corpus_mod_omega (n : ℕ) (h : n + 3 = 10) : n = 7 := by
  omega
