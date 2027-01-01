import Mathlib

-- Extracted from mathlib4 (Apache-2.0), see corpus.py for exact provenance.
namespace CompactTest
universe u

-- MathlibTest/Tactic/Ring/Ring.lean:21
theorem p1 (x y : ℕ) : x + y = y + x := by ring

-- MathlibTest/Tactic/Ring/Ring.lean:22
theorem p2 (x y : ℕ) : x + y + y = 2 * y + x := by ring

-- MathlibTest/Tactic/Ring/Ring.lean:25
theorem p3 {α} [CommRing α] (x y : α) : x + y + y - x = 2 * y := by ring

-- MathlibTest/Tactic/Ring/Ring.lean:26
theorem p4 {α} [CommSemiring α] (x y : α) : (x + y)^2 = x^2 + 2 • x * y + y^2 := by ring

-- MathlibTest/Tactic/Ring/Ring.lean:28
theorem p5 (x y : ℕ) : (x + y) ^ 3 = x ^ 3 + y ^ 3 + 3 * (x * y ^ 2 + x ^ 2 * y) := by ring

-- MathlibTest/Tactic/Ring/Ring.lean:30
theorem p6 (x y : ℝ) : (x + y) ^ 3 = x ^ 3 + y ^ 3 + 3 * (x * y ^ 2 + x ^ 2 * y) := by ring

-- MathlibTest/Tactic/Linarith/Basic.lean:89
theorem p7 (ε : Rat) (h1 : 0 < ε) : ε / 2 < ε := by linarith

-- MathlibTest/Tactic/Linarith/Basic.lean:94
theorem p8 (x : Rat) (h : 0 < x) : 0 < x/1 := by linarith

-- MathlibTest/Tactic/Linarith/Basic.lean:97
theorem p9 (x : Rat) (h : x < 0) : 0 < x/(-1) := by linarith

-- MathlibTest/Tactic/Linarith/Basic.lean:103
theorem p10 (x : Rat) (h : 0 < x) : 0 < x/2/3 := by linarith

-- MathlibTest/Tactic/FieldSimp.lean:716
theorem p11 {x y : ℚ} (h : x + y ≠ 0) : x / (x + y) + y / (x + y) = 1 := by field_simp

-- MathlibTest/Tactic/FieldSimp.lean:717
theorem p12 {x : ℚ} (hx : x ≠ 0) : x * x⁻¹ = 1 := by field_simp

-- MathlibTest/Tactic/FieldSimp.lean:718
theorem p13 {x : ℚ} : x ^ 2 * x⁻¹ = x := by field_simp

-- MathlibTest/Simps.lean:589
theorem p14 {α β} [Semigroup α] [Semigroup β] (x y : α × β) : (x * y).1 = x.1 * y.1 := by simp

-- MathlibTest/Tactic/NormNum/Ext.lean:389
theorem p15 : (([1, 2, 1, 3] : List ℚ).map (fun i => i^2)).sum = 15 := by norm_num

-- MathlibTest/Tactic/NormNum/Ext.lean:595
theorem p16 : Real.sqrt 25 = 5 := by norm_num

-- MathlibTest/Tactic/NormNum/Ext.lean:596
theorem p17 : Real.sqrt (25 / 16) = 5 / 4 := by norm_num

-- MathlibTest/Tactic/NormNum/Ext.lean:600
theorem p18 : Real.sqrt (-37) = 0 := by norm_num

-- Mathlib/Basic/Complex/Basic.lean:66
theorem p19 {p : ℂ → Prop} : (∀ x, p x) ↔ ∀ a b, p ⟨a, b⟩ := by aesop

-- Mathlib/Basic/Complex/Basic.lean:67
theorem p20 {p : ℂ → Prop} : (∃ x, p x) ↔ ∃ a b, p ⟨a, b⟩ := by aesop

-- MathlibTest/TCSynth.lean:57
open Real in
theorem p21 : Circle.exp (2 * π) = 1 := by simp

-- MathlibTest/TCSynth.lean:66
open Complex in
theorem p22 (x : ℝ) : ‖cos x + sin x * I‖ = 1 := by simp

-- MathlibTest/CategoryTheory/ConcreteCategory/Grp.lean:13
open CategoryTheory GrpCat in
theorem p23 (X : Type u) [Group X] : ⇑(𝟙 (of X)) = id := by simp

-- MathlibTest/CategoryTheory/ConcreteCategory/Grp.lean:21
open CategoryTheory GrpCat in
theorem p24 {X Y Z : GrpCat} (f : X ⟶ Y) (g : Y ⟶ Z) : ⇑(f ≫ g) = ⇑g ∘ ⇑f := by simp

-- MathlibTest/CategoryTheory/ConcreteCategory/Grp.lean:37
open CategoryTheory GrpCat in
theorem p25 {X Y Z : GrpCat} (f : X ⟶ Y) (g : Y ⟶ Z) (x : X) : (f ≫ g) x = g (f x) := by simp

-- MathlibTest/CategoryTheory/ConcreteCategory/Grp.lean:39
open CategoryTheory GrpCat in
theorem p26 {X Y : GrpCat} (e : X ≅ Y) (x : X) : e.inv (e.hom x) = x := by simp

-- MathlibTest/CategoryTheory/ConcreteCategory/Grp.lean:41
open CategoryTheory GrpCat in
theorem p27 {X Y : GrpCat} (e : X ≅ Y) (y : Y) : e.hom (e.inv y) = y := by simp

-- Mathlib/Data/Nat/ModEq.lean:135, explicit parameters
theorem modEq (a m b : ℕ) : m * a + b ≡ b [MOD m] := by simp [Nat.ModEq]
theorem bounds (n m : ℕ) (h : n < m) : n + 1 ≤ m := by omega
theorem tc : Nonempty (Group ℚˣ) := ⟨inferInstance⟩

end CompactTest
