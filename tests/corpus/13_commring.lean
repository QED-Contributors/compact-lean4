import Mathlib

theorem corpus_commring_hom (R S : Type*) [CommRing R] [CommRing S] (f : R →+* S) (a b : R) :
    f ((a + b) ^ 2) = f a ^ 2 + 2 * f a * f b + f b ^ 2 := by
  simp only [map_pow, map_add, map_mul, map_ofNat]
  ring

theorem corpus_ideal_mem (R : Type*) [CommRing R] (I : Ideal R) (a b : R)
    (ha : a ∈ I) (hb : b ∈ I) : a + 2 * b ∈ I := by
  exact I.add_mem ha (I.mul_mem_left 2 hb)
