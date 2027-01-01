import Mathlib


theorem packedRing (x y : ℝ) : (x + y)^2 = x^2 + 2*x*y + y^2 := by
  ring


example (x : ℕ) : x + 0 = x := by
  simp


theorem QED.remainder :
    ∀ n a b c : Nat, Nat.ModEq n a c → Nat.ModEq n b c → b < n → a % n = b :=
  fun _ _ _ _ ha hb h => Nat.mod_eq_of_modEq (ha.trans hb.symm) h

#print axioms QED.remainder
example (n m : ℕ) (h : n < m) : n + 1 ≤ m := by omega
