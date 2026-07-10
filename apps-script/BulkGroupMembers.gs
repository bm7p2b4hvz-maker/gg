/**
 * Bulk add Google Group members from a Google Sheet and send welcome emails.
 *
 * Sheet layout (row 1 = headers):
 *   A: email
 *   B: group (optional if DEFAULT_GROUP_EMAIL is set)
 *   C: role (optional, defaults to MEMBER)
 *   D: status (auto-filled by script)
 *   E: detail (auto-filled by script)
 *
 * Menu: Extensions > Google Groups Bulk Add > Process pending rows
 */

const CONFIG = {
  DEFAULT_GROUP_EMAIL: '',
  WELCOME_SUBJECT: 'Welcome to {{group_name}}',
  WELCOME_HTML: [
    '<p>Hi,</p>',
    '<p>You have been added to <strong>{{group_name}}</strong>.</p>',
    '<p>Welcome aboard!</p>',
  ].join(''),
  SEND_WELCOME_EMAIL: true,
  STATUS_COLUMN: 4,
  DETAIL_COLUMN: 5,
};

const MENU_NAME = 'Google Groups Bulk Add';

function onOpen() {
  SpreadsheetApp.getUi()
    .createMenu(MENU_NAME)
    .addItem('Process pending rows', 'processPendingRows')
    .addItem('Process selected rows', 'processSelectedRows')
    .addToUi();
}

function processPendingRows() {
  const sheet = SpreadsheetApp.getActiveSheet();
  const lastRow = sheet.getLastRow();
  if (lastRow < 2) {
    SpreadsheetApp.getUi().alert('No member rows found.');
    return;
  }

  const values = sheet.getRange(2, 1, lastRow - 1, CONFIG.DETAIL_COLUMN).getValues();
  let processed = 0;

  values.forEach((row, index) => {
    const rowNumber = index + 2;
    const status = String(row[CONFIG.STATUS_COLUMN - 1] || '').trim();
    if (status) {
      return;
    }
    processMemberRow_(sheet, rowNumber, row);
    processed += 1;
  });

  SpreadsheetApp.getUi().alert(`Processed ${processed} row(s).`);
}

function processSelectedRows() {
  const sheet = SpreadsheetApp.getActiveSheet();
  const range = sheet.getActiveRange();
  const startRow = range.getRow();
  const numRows = range.getNumRows();

  if (startRow < 2) {
    SpreadsheetApp.getUi().alert('Select one or more data rows (not the header).');
    return;
  }

  for (let offset = 0; offset < numRows; offset += 1) {
    const rowNumber = startRow + offset;
    const row = sheet.getRange(rowNumber, 1, 1, CONFIG.DETAIL_COLUMN).getValues()[0];
    processMemberRow_(sheet, rowNumber, row);
  }

  SpreadsheetApp.getUi().alert(`Processed ${numRows} selected row(s).`);
}

function processMemberRow_(sheet, rowNumber, row) {
  const email = String(row[0] || '').trim();
  const group = String(row[1] || CONFIG.DEFAULT_GROUP_EMAIL || '').trim();
  const role = String(row[2] || 'MEMBER').trim().toUpperCase();

  if (!email) {
    writeStatus_(sheet, rowNumber, 'error', 'Missing email');
    return;
  }
  if (!group) {
    writeStatus_(sheet, rowNumber, 'error', 'Missing group');
    return;
  }
  if (!['MEMBER', 'MANAGER', 'OWNER'].includes(role)) {
    writeStatus_(sheet, rowNumber, 'error', 'Role must be MEMBER, MANAGER, or OWNER');
    return;
  }

  try {
    if (isMember_(group, email)) {
      writeStatus_(sheet, rowNumber, 'skipped', 'Already a member');
      return;
    }

    AdminDirectory.Members.insert(
      {
        email: email,
        role: role,
        type: 'USER',
      },
      group
    );

    if (CONFIG.SEND_WELCOME_EMAIL) {
      sendWelcomeEmail_(email, group);
    }

    writeStatus_(sheet, rowNumber, 'added', 'Member inserted');
  } catch (error) {
    writeStatus_(sheet, rowNumber, 'error', String(error));
  }
}

function isMember_(groupEmail, memberEmail) {
  try {
    AdminDirectory.Members.get(groupEmail, memberEmail);
    return true;
  } catch (error) {
    return false;
  }
}

function sendWelcomeEmail_(email, groupEmail) {
  const context = {
    email: email,
    group: groupEmail,
    group_name: groupEmail,
    member_email: email,
  };

  MailApp.sendEmail({
    to: email,
    subject: renderTemplate_(CONFIG.WELCOME_SUBJECT, context),
    htmlBody: renderTemplate_(CONFIG.WELCOME_HTML, context),
  });
}

function renderTemplate_(template, context) {
  return Object.keys(context).reduce((output, key) => {
    return output.replace(new RegExp(`{{${key}}}`, 'g'), context[key]);
  }, template);
}

function writeStatus_(sheet, rowNumber, status, detail) {
  sheet.getRange(rowNumber, CONFIG.STATUS_COLUMN).setValue(status);
  sheet.getRange(rowNumber, CONFIG.DETAIL_COLUMN).setValue(detail);
}
