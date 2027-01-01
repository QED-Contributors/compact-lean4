import Mathlib

theorem corpus_linear_map (R M N : Type*) [CommRing R] [AddCommGroup M] [Module R M]
    [AddCommGroup N] [Module R N] (f : M →ₗ[R] N) (a b : R) (x y : M) :
    f (a • x + b • y) = a • f x + b • f y := by
  simp [map_add, map_smul]
