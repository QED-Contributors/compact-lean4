import Mathlib

theorem corpus_modeq_add_mul (a b c d n : ℕ) (h1 : a ≡ b [MOD n]) (h2 : c ≡ d [MOD n]) :
    a * c + b ≡ b * d + a [MOD n] := by
  exact (h1.mul h2).add h1.symm

theorem corpus_modeq_pow (a b k n : ℕ) (h : a ≡ b [MOD n]) : a ^ k ≡ b ^ k [MOD n] :=
  h.pow k

theorem corpus_modeq_crt (x : ℕ) (h3 : x ≡ 1 [MOD 3]) (h5 : x ≡ 1 [MOD 5]) :
    x ≡ 1 [MOD 15] := by
  have hc : Nat.Coprime 3 5 := by decide
  exact (Nat.modEq_and_modEq_iff_modEq_mul hc).mp ⟨h3, h5⟩
