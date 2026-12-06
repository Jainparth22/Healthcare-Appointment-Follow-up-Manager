"""Curated ICD-10 starter list (WHO numbering) - the diagnoses seen most often in
primary care / general practice.

This is deliberately *not* the full classification (~12,000 codes; licensed by
WHO). Load the complete list with ``python -m app.refdata import-icd file.csv``
(columns: code,title[,chapter]) or from the admin "Drugs & codes" page. Until
then, a doctor can still record any well-formed code with its own title.
"""
from __future__ import annotations

CHAPTERS = {
    "A": "Infectious diseases", "B": "Infectious diseases", "C": "Neoplasms", "D": "Blood & immune",
    "E": "Endocrine, nutritional & metabolic", "F": "Mental & behavioural", "G": "Nervous system",
    "H": "Eye & ear", "I": "Circulatory system", "J": "Respiratory system", "K": "Digestive system",
    "L": "Skin", "M": "Musculoskeletal", "N": "Genitourinary", "O": "Pregnancy & childbirth",
    "R": "Symptoms & signs", "S": "Injury", "T": "Injury, poisoning & external causes", "Z": "Health-service contact",
}

_RAW = """
A01.0|Typhoid fever
A03.9|Shigellosis, unspecified
A04.9|Bacterial intestinal infection, unspecified
A06.0|Acute amoebic dysentery
A08.4|Viral intestinal infection, unspecified
A09|Diarrhoea and gastroenteritis of presumed infectious origin
A15.9|Respiratory tuberculosis, unspecified
A16.2|Tuberculosis of lung, without mention of bacteriological or histological confirmation
A37.9|Whooping cough, unspecified
A38|Scarlet fever
A41.9|Sepsis, unspecified
A46|Erysipelas
A90|Dengue fever [classical dengue]
A91|Dengue haemorrhagic fever
A92.0|Chikungunya virus disease
B00.9|Herpesviral infection, unspecified
B01.9|Varicella without complication
B02.9|Zoster without complication
B05.9|Measles without complication
B06.9|Rubella without complication
B15.9|Hepatitis A without hepatic coma
B16.9|Acute hepatitis B without delta-agent and without hepatic coma
B17.1|Acute hepatitis C
B19.9|Unspecified viral hepatitis without hepatic coma
B26.9|Mumps without complication
B34.9|Viral infection, unspecified
B35.9|Dermatophytosis, unspecified
B36.0|Pityriasis versicolor
B37.9|Candidiasis, unspecified
B50.9|Plasmodium falciparum malaria, unspecified
B51.9|Plasmodium vivax malaria without complication
B54|Unspecified malaria
B76.9|Hookworm disease, unspecified
B77.9|Ascariasis, unspecified
B82.9|Intestinal parasitism, unspecified
B85.0|Pediculosis due to Pediculus humanus capitis
B86|Scabies
D50.9|Iron deficiency anaemia, unspecified
D51.9|Vitamin B12 deficiency anaemia, unspecified
D64.9|Anaemia, unspecified
D69.6|Thrombocytopenia, unspecified
E03.9|Hypothyroidism, unspecified
E05.9|Thyrotoxicosis, unspecified
E10.9|Type 1 diabetes mellitus without complications
E11.2|Type 2 diabetes mellitus with renal complications
E11.4|Type 2 diabetes mellitus with neurological complications
E11.5|Type 2 diabetes mellitus with peripheral circulatory complications
E11.9|Type 2 diabetes mellitus without complications
E14.9|Unspecified diabetes mellitus without complications
E16.2|Hypoglycaemia, unspecified
E46|Unspecified protein-energy malnutrition
E53.8|Deficiency of other specified B group vitamins
E55.9|Vitamin D deficiency, unspecified
E66.9|Obesity, unspecified
E78.0|Pure hypercholesterolaemia
E78.2|Mixed hyperlipidaemia
E78.5|Hyperlipidaemia, unspecified
E86|Volume depletion
E87.6|Hypokalaemia
F17.2|Nicotine dependence
F32.0|Mild depressive episode
F32.1|Moderate depressive episode
F32.9|Depressive episode, unspecified
F41.0|Panic disorder [episodic paroxysmal anxiety]
F41.1|Generalized anxiety disorder
F41.9|Anxiety disorder, unspecified
F43.2|Adjustment disorders
F51.0|Nonorganic insomnia
G20|Parkinson disease
G40.9|Epilepsy, unspecified
G43.0|Migraine without aura
G43.9|Migraine, unspecified
G44.2|Tension-type headache
G47.0|Insomnia
G56.0|Carpal tunnel syndrome
G62.9|Polyneuropathy, unspecified
H00.0|Hordeolum and other deep inflammation of eyelid
H10.9|Conjunctivitis, unspecified
H25.9|Senile cataract, unspecified
H52.1|Myopia
H52.4|Presbyopia
H60.9|Otitis externa, unspecified
H65.9|Nonsuppurative otitis media, unspecified
H66.9|Otitis media, unspecified
H81.1|Benign paroxysmal vertigo
H91.9|Hearing loss, unspecified
I10|Essential (primary) hypertension
I11.9|Hypertensive heart disease without (congestive) heart failure
I20.9|Angina pectoris, unspecified
I21.9|Acute myocardial infarction, unspecified
I25.1|Atherosclerotic heart disease
I25.9|Chronic ischaemic heart disease, unspecified
I48|Atrial fibrillation and flutter
I50.9|Heart failure, unspecified
I63.9|Cerebral infarction, unspecified
I64|Stroke, not specified as haemorrhage or infarction
I73.9|Peripheral vascular disease, unspecified
I83.9|Varicose veins of lower extremities without ulcer or inflammation
I84.9|Haemorrhoids, unspecified, without complication
I95.9|Hypotension, unspecified
J00|Acute nasopharyngitis [common cold]
J01.9|Acute sinusitis, unspecified
J02.9|Acute pharyngitis, unspecified
J03.9|Acute tonsillitis, unspecified
J04.0|Acute laryngitis
J06.9|Acute upper respiratory infection, unspecified
J10.1|Influenza with other respiratory manifestations, seasonal influenza virus identified
J11.1|Influenza with other respiratory manifestations, virus not identified
J18.9|Pneumonia, unspecified
J20.9|Acute bronchitis, unspecified
J21.9|Acute bronchiolitis, unspecified
J30.1|Allergic rhinitis due to pollen
J30.4|Allergic rhinitis, unspecified
J32.9|Chronic sinusitis, unspecified
J35.0|Chronic tonsillitis
J40|Bronchitis, not specified as acute or chronic
J44.9|Chronic obstructive pulmonary disease, unspecified
J45.0|Predominantly allergic asthma
J45.9|Asthma, unspecified
K02.9|Dental caries, unspecified
K21.9|Gastro-oesophageal reflux disease without oesophagitis
K25.9|Gastric ulcer, unspecified as acute or chronic, without haemorrhage or perforation
K26.9|Duodenal ulcer, unspecified as acute or chronic, without haemorrhage or perforation
K29.7|Gastritis, unspecified
K30|Dyspepsia
K35.8|Acute appendicitis, other and unspecified
K40.9|Unilateral or unspecified inguinal hernia, without obstruction or gangrene
K52.9|Noninfective gastroenteritis and colitis, unspecified
K58.9|Irritable bowel syndrome without diarrhoea
K59.0|Constipation
K76.0|Fatty (change of) liver, not elsewhere classified
K80.2|Calculus of gallbladder without cholecystitis
K92.2|Gastrointestinal haemorrhage, unspecified
L01.0|Impetigo
L02.9|Cutaneous abscess, furuncle and carbuncle, unspecified
L03.9|Cellulitis, unspecified
L08.9|Local infection of skin and subcutaneous tissue, unspecified
L20.9|Atopic dermatitis, unspecified
L21.9|Seborrhoeic dermatitis, unspecified
L23.9|Allergic contact dermatitis, unspecified cause
L29.9|Pruritus, unspecified
L30.9|Dermatitis, unspecified
L40.9|Psoriasis, unspecified
L50.9|Urticaria, unspecified
L65.9|Nonscarring hair loss, unspecified
L70.0|Acne vulgaris
M10.9|Gout, unspecified
M13.9|Arthritis, unspecified
M15.9|Polyarthrosis, unspecified
M17.9|Gonarthrosis [arthrosis of knee], unspecified
M19.9|Arthrosis, unspecified
M25.5|Pain in joint
M54.2|Cervicalgia
M54.4|Lumbago with sciatica
M54.5|Low back pain
M54.9|Dorsalgia, unspecified
M75.1|Rotator cuff syndrome
M77.1|Lateral epicondylitis
M79.1|Myalgia
M79.6|Pain in limb
M81.9|Osteoporosis, unspecified
N10|Acute tubulo-interstitial nephritis
N18.9|Chronic kidney disease, unspecified
N20.0|Calculus of kidney
N20.9|Urinary calculus, unspecified
N30.0|Acute cystitis
N39.0|Urinary tract infection, site not specified
N40|Hyperplasia of prostate
N76.0|Acute vaginitis
N80.9|Endometriosis, unspecified
N83.2|Other and unspecified ovarian cysts
N91.2|Amenorrhoea, unspecified
N92.6|Irregular menstruation, unspecified
N93.9|Abnormal uterine and vaginal bleeding, unspecified
N94.6|Dysmenorrhoea, unspecified
N95.1|Menopausal and female climacteric states
O14.9|Pre-eclampsia, unspecified
O21.9|Vomiting of pregnancy, unspecified
O24.4|Diabetes mellitus arising in pregnancy
R00.0|Tachycardia, unspecified
R00.2|Palpitations
R03.0|Elevated blood-pressure reading, without diagnosis of hypertension
R04.0|Epistaxis
R05|Cough
R06.0|Dyspnoea
R07.0|Pain in throat
R07.4|Chest pain, unspecified
R10.1|Pain localized to upper abdomen
R10.4|Other and unspecified abdominal pain
R11|Nausea and vomiting
R19.7|Diarrhoea, unspecified
R21|Rash and other nonspecific skin eruption
R25.2|Cramp and spasm
R31|Unspecified haematuria
R35|Polyuria
R42|Dizziness and giddiness
R50.9|Fever, unspecified
R51|Headache
R52.9|Pain, unspecified
R53|Malaise and fatigue
R55|Syncope and collapse
R60.9|Oedema, unspecified
R63.4|Abnormal weight loss
R73.9|Hyperglycaemia, unspecified
S01.9|Open wound of head, part unspecified
S52.5|Fracture of lower end of radius
S61.9|Open wound of wrist and hand, part unspecified
S93.4|Sprain and strain of ankle
T14.1|Open wound of unspecified body region
T14.2|Fracture of unspecified body region
T14.3|Dislocation, sprain and strain of unspecified body region
T14.9|Injury, unspecified
T30.0|Burn of unspecified body region, unspecified degree
T78.2|Anaphylactic shock, unspecified
T78.4|Allergy, unspecified
Z00.0|General medical examination
Z00.1|Routine child health examination
Z09|Follow-up examination after completed treatment
Z23|Need for immunization against single bacterial diseases
Z25.1|Need for immunization against influenza
Z34.9|Supervision of normal pregnancy, unspecified
Z39.2|Routine postpartum follow-up
Z71.3|Dietary counselling and surveillance
Z71.9|Counselling, unspecified
Z76.0|Issue of repeat prescription
"""


def rows() -> list[tuple[str, str, str]]:
    out = []
    for line in _RAW.strip().splitlines():
        code, title = line.split("|", 1)
        out.append((code.strip(), title.strip(), CHAPTERS.get(code[0], "Other")))
    return out
