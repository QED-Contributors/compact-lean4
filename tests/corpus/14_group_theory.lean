import Mathlib

theorem corpus_group_conj (G : Type*) [Group G] (g a b : G) :
    (g * a * g⁻¹) * (g * b * g⁻¹) = g * (a * b) * g⁻¹ := by
  group

theorem corpus_subgroup_inv (G : Type*) [Group G] (H : Subgroup G) (x y : G)
    (hx : x ∈ H) (hy : y ∈ H) : x * y⁻¹ ∈ H :=
  H.mul_mem hx (H.inv_mem hy)
