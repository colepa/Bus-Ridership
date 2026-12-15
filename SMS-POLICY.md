# Bus Ridership demo: SMS policy

Bus Ridership is a personal prototype run by Cole Paris. It sends text alerts
when a test student taps an RFID card on a bus reader. It is not a commercial
service, and no real students are involved: every "student" is a made-up test
user.

## Opt-in

- Recipients are the account owner, Cole Paris, and at most a few coworkers
  helping test the prototype. There is no public sign-up.
- Consent is verbal. Before texts are turned on for a number, the recipient
  is read the script below and must answer "yes". The owner then turns texts
  on for that number by hand, and the date of consent is saved with it.
- Texts are only sent to numbers with a saved consent date. Numbers loaded
  from a file (a spreadsheet of parent contacts) are shown in the prototype
  for reference only and are never texted unless the steps above are done
  for that number.
- No phone numbers are bought or rented.

### Verbal consent script

> "Do you agree to receive automated text alerts from Bus Ridership demo at
> [phone number]? The texts say when a test student gets on or off a bus,
> usually a few a day. Message and data rates may apply. Reply HELP for help
> or STOP at any time to opt out. Consent is not a condition of anything. Do
> you agree?"

The number is added only after a clear "yes".

## Terms and conditions

- **What you get:** automated alerts saying a test student got on or off a
  bus, and at what time, with a short silent video clip (about 6 seconds) from the
  bus camera at the moment of the tap. Example: "Bus Ridership demo: Esme Reyes got on
  School Bus #5 at 7:42 AM. Reply STOP to opt out."
- **How often:** only when a card is tapped, usually a few messages a day.
  Some days have none.
- **Opt out:** reply **STOP** at any time and you will get no more messages.
  Reply **START** to opt back in.
- **Help:** reply **HELP**, or email cole.paris@verkada.com.
- **Cost:** message and data rates may apply.
- **No marketing:** the prototype never sends advertising or promotional
  content.
- Carriers are not liable for delayed or undelivered messages.

## Privacy policy

- **What we store:** the recipient's phone number, in a private settings file
  on the owner's computer. It is never committed to the code repository.
- **What we don't do:** phone numbers and opt-in consent are never sold,
  rented or shared with third parties for marketing.
- **Who sees it:** Twilio, which delivers the texts, receives the phone number,
  message text and video clip for that purpose only.
- **Video:** each clip is made from the test bus camera, stored only until
  it is sent, then deleted from the owner's computer within 10 minutes.
- **Student data:** all student names are made-up test users. No real student
  information is collected, stored or sent.
- **Removal:** reply STOP or email cole.paris@verkada.com, and the number is deleted
  from the settings file.

Last updated: December 3, 2026
