# WhatsApp templates (Fast2SMS) — मजकूर आणि सेटअप

हे templates Fast2SMS panel → **WhatsApp → Templates → Create** मध्ये टाका आणि approve करून घ्या.

**नियम (approve होण्यासाठी):**

1. **Category: Utility** निवडा (Marketing नाही). Utility साठी सुमारे ₹0.25 प्रति message लागतात.
2. **Language:** templates मराठी + English दोन्हीत आहेत. Panel मध्ये जी भाषा निवडाल (उदा. `en`), तीच app मध्ये **Language code** म्हणून येईल. Templates dropdown मधून निवडल्यास ती आपोआप येते.
3. **Template name** lowercase मध्ये आणि `_` वापरून ठेवा. खाली सुचवलेली नावे वापरल्यास सोपे जाईल.
4. Panel मध्ये प्रत्येक `{{n}}` साठी एक **sample value** द्यावी लागते. खाली दिलेल्या दिल्या तरी चालतील.
5. Template कधीही variable ने **सुरू किंवा संपत** नाही. खालचे सर्व templates या नियमानुसारच लिहिलेले आहेत.
6. `{{n}}` चा **क्रम बदलू नका.** App तोच क्रम default म्हणून वापरतो. बदलायचाच असेल तर app मध्ये **WhatsApp → Messages** मध्ये क्रम बदलता येतो.

Approve झाल्यावर: app मध्ये **WhatsApp → Messages** → संदेश उघडा → template निवडा → **Save** → **Send test**.

---

## 1. नवीन भाडे बिल · `rent_bill_v1`
Variables: {{1}} नाव, {{2}} महिना, {{3}} दुकान, {{4}} रक्कम, {{5}} शेवटची तारीख

```
नमस्कार {{1}}, {{2}} चे दुकान {{3}} चे भाडे बिल ₹{{4}} तयार झाले आहे. कृपया {{5}} पर्यंत भरा.
Hello {{1}}, your rent bill for {{2}} (shop {{3}}) of Rs {{4}} is ready. Please pay by {{5}}.
धन्यवाद.
```
Sample: Ravi Patil | Dec 2026 | A-101 | 10,000 | 10 Dec 2026

## 2. नवीन वीज बिल · `electricity_bill_v1`
Variables: {{1}} नाव, {{2}} महिना, {{3}} दुकान, {{4}} रक्कम, {{5}} शेवटची तारीख

```
नमस्कार {{1}}, {{2}} चे दुकान {{3}} चे वीज बिल ₹{{4}} तयार झाले आहे. कृपया {{5}} पर्यंत भरा.
Hello {{1}}, your electricity bill for {{2}} (shop {{3}}) of Rs {{4}} is ready. Please pay by {{5}}.
धन्यवाद.
```

## 3. इतर नवीन बिल · `other_bill_v1`
Variables: {{1}} नाव, {{2}} बिलाचा प्रकार, {{3}} दुकान, {{4}} रक्कम, {{5}} शेवटची तारीख

```
नमस्कार {{1}}, दुकान {{3}} साठी {{2}} चे बिल ₹{{4}} तयार झाले आहे. कृपया {{5}} पर्यंत भरा.
Hello {{1}}, a {{2}} bill of Rs {{4}} for shop {{3}} is ready. Please pay by {{5}}.
धन्यवाद.
```

## 4. उशिराचा दंड · `late_fee_v1`
Variables: {{1}} नाव, {{2}} दंड रक्कम, {{3}} कोणत्या बिलासाठी, {{4}} एकूण बाकी

```
नमस्कार {{1}}, {{3}} बिल वेळेत न भरल्यामुळे ₹{{2}} उशिराचा दंड लागला आहे. आता एकूण बाकी ₹{{4}} आहे.
Hello {{1}}, a late fee of Rs {{2}} was added for the {{3}} bill. Your total due is now Rs {{4}}.
कृपया लवकर भरा.
```

## 5. पैसे मिळाले (पावती) · `payment_receipt_v1`
Variables: {{1}} नाव, {{2}} रक्कम, {{3}} पावती क्र., {{4}} दिनांक, {{5}} कशासाठी, {{6}} आगाऊ रक्कम

```
नमस्कार {{1}}, ₹{{2}} मिळाले. पावती क्र. {{3}}, दिनांक {{4}}. कशासाठी: {{5}}. तुमची आगाऊ रक्कम: ₹{{6}}.
Hello {{1}}, we received Rs {{2}}. Receipt no. {{3}} dated {{4}}, for: {{5}}. Advance balance: Rs {{6}}.
धन्यवाद.
```
Sample: Ravi Patil | 35,000 | R-00102 | 13 Dec 2026 | Sep-Nov 2026 Rent | 5,000

**PDF सह (ऐच्छिक) · `payment_receipt_pdf_v1`:** वरचाच मजकूर, पण **Header = Document** निवडा. App मध्ये या संदेशासाठी "Attach receipt PDF" ✓ करा आणि Setup मध्ये **Public website address** भरा.

## 6. ऑनलाइन पैसे भरले · `online_payment_v1`
Variables: {{1}} नाव, {{2}} रक्कम, {{3}} पावती क्र., {{4}} कशासाठी

```
नमस्कार {{1}}, तुमचे ऑनलाइन ₹{{2}} यशस्वीरित्या मिळाले. पावती क्र. {{3}} ({{4}}).
Hello {{1}}, your online payment of Rs {{2}} was successful. Receipt no. {{3}} ({{4}}).
धन्यवाद.
```

## 7. रीडिंग मंजूर · `reading_approved_v1`
Variables: {{1}} नाव, {{2}} दुकान, {{3}} रीडिंग, {{4}} युनिट, {{5}} बिल रक्कम

```
नमस्कार {{1}}, दुकान {{2}} चे मीटर रीडिंग {{3}} मंजूर झाले. वापर {{4}} युनिट, बिल ₹{{5}}.
Hello {{1}}, the meter reading {{3}} for shop {{2}} is approved. Usage {{4}} units, bill Rs {{5}}.
धन्यवाद.
```

## 8. रीडिंग नाकारले · `reading_rejected_v1`
Variables: {{1}} नाव, {{2}} दुकान, {{3}} कारण, {{4}} लॉगिन लिंक

```
नमस्कार {{1}}, दुकान {{2}} चे मीटर रीडिंग स्वीकारले नाही. कारण: {{3}}. कृपया नवीन फोटो पाठवा: {{4}} .
Hello {{1}}, the meter reading for shop {{2}} was not accepted. Reason: {{3}}. Please send a new photo: {{4}} .
धन्यवाद.
```

## 9. आगाऊ रक्कम परत · `advance_refund_v1`
Variables: {{1}} नाव, {{2}} रक्कम, {{3}} दिनांक, {{4}} उरलेली आगाऊ रक्कम

```
नमस्कार {{1}}, तुमच्या आगाऊ रकमेतून ₹{{2}} दिनांक {{3}} रोजी परत दिले. उरलेली आगाऊ रक्कम: ₹{{4}}.
Hello {{1}}, Rs {{2}} of your advance was refunded on {{3}}. Remaining advance: Rs {{4}}.
धन्यवाद.
```

## 10. अनामत मिळाली · `deposit_received_v1`
Variables: {{1}} नाव, {{2}} रक्कम, {{3}} दुकान, {{4}} बाकी अनामत

```
नमस्कार {{1}}, दुकान {{3}} साठी ₹{{2}} अनामत रक्कम मिळाली. बाकी अनामत: ₹{{4}}.
Hello {{1}}, we received a deposit of Rs {{2}} for shop {{3}}. Deposit still due: Rs {{4}}.
धन्यवाद.
```

## 11. करारपत्र उपलब्ध · `agreement_uploaded_v1`
Variables: {{1}} नाव, {{2}} दुकान, {{3}} लॉगिन लिंक

```
नमस्कार {{1}}, दुकान {{2}} चे करारपत्र app मध्ये उपलब्ध आहे. येथे पहा: {{3}} .
Hello {{1}}, the agreement for shop {{2}} is now available in the app: {{3}} .
धन्यवाद.
```

## 12. स्वागत · `welcome_tenant_v1`
Variables: {{1}} नाव, {{2}} दुकान, {{3}} मोबाईल, {{4}} लॉगिन लिंक

```
नमस्कार {{1}}, स्वागत आहे! दुकान {{2}} साठी तुमची बिले आणि पावत्या app मध्ये पाहता येतील. लॉगिन: {{4}} , मोबाईल {{3}}. पासवर्डसाठी ऑफिसशी संपर्क करा.
Hello {{1}}, welcome! You can see bills and receipts for shop {{2}} in the app. Login: {{4}} with mobile {{3}}. Please ask the office for your password.
धन्यवाद.
```

## 13. शेवटच्या तारखेची आठवण · `payment_due_reminder_v1`
Variables: {{1}} नाव, {{2}} रक्कम, {{3}} बिलांचे प्रकार, {{4}} शेवटची तारीख, {{5}} लिंक

```
नमस्कार {{1}}, {{3}} चे ₹{{2}} भरण्याची शेवटची तारीख {{4}} आहे. तपशील: {{5}} .
Hello {{1}}, Rs {{2}} for {{3}} is due on {{4}}. Details: {{5}} .
आधीच भरले असल्यास कृपया दुर्लक्ष करा.
```

## 14. थकबाकी आठवण · `overdue_reminder_v1`
Variables: {{1}} नाव, {{2}} एकूण बाकी, {{3}} दुकान, {{4}} किती महिने, {{5}} लिंक

```
नमस्कार {{1}}, दुकान {{3}} चे ₹{{2}} बाकी आहेत ({{4}} महिने). कृपया लवकर भरा. तपशील: {{5}} .
Hello {{1}}, Rs {{2}} is pending for shop {{3}} ({{4}} months). Please pay soon. Details: {{5}} .
आधीच भरले असल्यास कृपया दुर्लक्ष करा.
```
(नम्र भाषा ठेवा. "कारवाई करू" असे शब्द वापरल्यास Meta template नाकारू शकते.)

## 15. मीटर रीडिंग आठवण · `meter_reading_reminder_v1`
Variables: {{1}} नाव, {{2}} दुकान, {{3}} शेवटची तारीख, {{4}} लिंक

```
नमस्कार {{1}}, दुकान {{2}} चे या महिन्याचे मीटर रीडिंग {{3}} पर्यंत पाठवा: {{4}} .
Hello {{1}}, please send this month's meter reading for shop {{2}} by {{3}}: {{4}} .
धन्यवाद.
```

## 16. करार संपत आहे · `agreement_expiring_v1`
Variables: {{1}} नाव, {{2}} दुकान, {{3}} संपण्याची तारीख, {{4}} उरलेले दिवस

```
नमस्कार {{1}}, दुकान {{2}} चा करार {{3}} रोजी संपत आहे ({{4}} दिवस बाकी). नूतनीकरणासाठी ऑफिसशी संपर्क करा.
Hello {{1}}, the agreement for shop {{2}} ends on {{3}} ({{4}} days left). Please contact the office to renew.
धन्यवाद.
```

## 17. Admin: ऑनलाइन पैसे आले · `admin_online_payment_v1`
Variables: {{1}} भाडेकरू, {{2}} रक्कम, {{3}} दुकान, {{4}} पावती क्र.

```
Admin सूचना: {{1}} (दुकान {{3}}) यांनी ऑनलाइन ₹{{2}} भरले. पावती {{4}}.
Admin alert: {{1}} (shop {{3}}) paid Rs {{2}} online. Receipt {{4}}.
```

## 18. Admin: नवीन रीडिंग · `admin_reading_submitted_v1`
Variables: {{1}} भाडेकरू, {{2}} दुकान, {{3}} रीडिंग

```
Admin सूचना: {{1}} (दुकान {{2}}) यांनी मीटर रीडिंग {{3}} पाठवले आहे. कृपया तपासा.
Admin alert: {{1}} (shop {{2}}) sent meter reading {{3}}. Please review.
```

## 19. Admin: रोजचा सारांश · `admin_daily_summary_v1`
Variables: {{1}} दिनांक, {{2}} आज मिळालेले, {{3}} पावत्या, {{4}} एकूण थकबाकी, {{5}} तपासायचे रीडिंग

```
आजचा सारांश ({{1}}): मिळाले ₹{{2}} ({{3}} पावत्या). एकूण थकबाकी ₹{{4}}. तपासायचे रीडिंग: {{5}}.
Daily summary ({{1}}): received Rs {{2}} ({{3}} receipts). Total pending Rs {{4}}. Readings to review: {{5}}.
```

---

## Server setup (एकदाच)

1. **Database:** काहीच करायचे नाही. Docker start होताना `python -m models.schema` नवीन tables आपोआप तयार करतो.
2. **Reminders cron** (सकाळी 10 आणि संध्याकाळी 6), host च्या crontab मध्ये:
   ```
   0 10,18 * * * docker exec <container> python -m services.notifications run
   ```
3. **Delivery status:** Fast2SMS panel → Webhooks → **Standard Webhook**, Method **POST**. URL app मधील **WhatsApp → Setup** मधून copy करा.
4. **PDF पावती:** Setup मध्ये **Public website address** (उदा. `https://rent.example.com`) भरा. हा address internet वरून उघडला पाहिजे.

## अडचणी (Troubleshooting)

| Log मध्ये दिसणारे | कारण | उपाय |
|---|---|---|
| Template name does not exist | नाव/भाषा चुकीची, किंवा template अजून approve नाही | Messages मध्ये dropdown मधून निवडा. Panel मध्ये status APPROVED आहे का पहा |
| Number of parameters does not match | Template मधील `{{n}}` संख्या आणि app मधील variables वेगळे | Messages मध्ये template पुन्हा निवडा (संख्या आपोआप जुळते) → Save |
| Could not reach Fast2SMS | Internet/Fast2SMS बंद | काही करायची गरज नाही. पुढच्या cron ला आपोआप retry होईल |
| Test mode is on but no test number | Test mode चालू, नंबर नाही | Setup मध्ये test number भरा |
| WhatsApp turned off for this tenant | भाडेकरूसाठी बंद | Users → Edit → "Send WhatsApp messages" ✓ |
| Public website address is not set | PDF template पण address नाही | Setup मध्ये address भरा, किंवा "Attach receipt PDF" काढा |
| Held until tomorrow: daily reminder limit | एका दिवसाची मर्यादा पूर्ण | उद्या आपोआप जाईल. मर्यादा Setup मध्ये बदलता येते |
