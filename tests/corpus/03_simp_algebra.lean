import Mathlib

theorem corpus_simp_finset (s t : Finset ℕ) (x : ℕ) :
    x ∈ (s ∪ t) \ (s ∩ t) ↔ (x ∈ s ∧ x ∉ t) ∨ (x ∈ t ∧ x ∉ s) := by
  simp only [Finset.mem_sdiff, Finset.mem_union, Finset.mem_inter]
  tauto

theorem corpus_simp_option (o : Option ℕ) (f : ℕ → ℕ) :
    (o.map f).isSome = o.isSome := by
  simp
