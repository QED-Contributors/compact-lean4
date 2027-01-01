import Mathlib

open CategoryTheory

theorem corpus_cat_iso_cancel {C : Type*} [Category C] {X Y Z : C}
    (e : X ≅ Y) (f : Y ⟶ Z) : e.inv ≫ e.hom ≫ f = f := by
  simp

theorem corpus_functor_map_comp {C D : Type*} [Category C] [Category D] (F : C ⥤ D)
    {X Y Z : C} (f : X ⟶ Y) (g : Y ⟶ Z) :
    F.map (f ≫ g) = F.map f ≫ F.map g := by
  simp
