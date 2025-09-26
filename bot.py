# -*- coding: utf-8 -*-
"""
A Telegram bot to generate Bakong KHQR codes for payments.

This bot now performs the following steps:
1.  User starts the bot and chooses a currency.
2.  User can either specify an amount or skip, allowing the payer to enter the amount.
3.  Bot generates a dynamic, single-use KHQR code and sends it as an image.
4.  A background task starts polling the Bakong API for payment status.
5.  Once the payment is confirmed ("PAID"), the bot retrieves the actual paid amount.
6.  The original QR code is deleted, and a confirmation message with the paid amount is sent.
7.  If the payment is not confirmed within 3 minutes, the QR code is deleted, and a timeout message is sent.
8.  The /cancel command can be used at any time, and /start is blocked while a payment is in progress.
"""

import logging
import os
import io
import time # Used for generating a unique bill number
import traceback # Import traceback for detailed error logging
import asyncio # Import asyncio for non-blocking operations
from bakong_khqr import KHQR # Import the new library
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode # Corrected import
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    CallbackQueryHandler,
    MessageHandler,
    filters,
)

# --- Configuration ---
# It's highly recommended to use environment variables for sensitive data.
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
BAKONG_API_TOKEN = os.environ.get("BAKONG_API_TOKEN")


# --- IMPORTANT: EDIT YOUR DETAILS HERE ---
# You MUST replace these placeholder values with your actual merchant information.
MERCHANT_DETAILS = {
    "bank_account": "hannsovanvathana@aclb",       # <-- Enter your Bakong account identifier here
    "merchant_name": "Hann Sovanvathana",   # <-- Enter your registered merchant name
    "merchant_city": "Phnom Penh",           # <-- Enter your merchant's city
    "store_label": "Hann Sovanvathana",      # <-- Enter the name of your shop or store
    "phone_number": "015702006",         # <-- Enter your contact phone number
    "terminal_label": "Cashier-01",        # <-- An identifier for the terminal or cashier
    
}


# --- Bot Setup ---

# Enable logging to see errors and bot activity
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

# Initialize KHQR instance globally
try:
    if "YOUR_BAKONG_API_TOKEN" in BAKONG_API_TOKEN:
         khqr = None
         logger.error("Using default placeholder for BAKONG_API_TOKEN. KHQR service will be disabled.")
    else:
        khqr = KHQR(BAKONG_API_TOKEN)
except Exception as e:
    khqr = None
    logger.error(f"Failed to initialize KHQR library. Is BAKONG_API_TOKEN valid? Error: {e}")


# Define conversation states
CHOOSING_CURRENCY, CHOOSING_AMOUNT_OPTION, TYPING_AMOUNT = range(3)


# --- Background Payment Polling Task ---

async def poll_for_payment(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    qr_message_id: int,
    md5_hash: str
):
    """
    Polls the Bakong API in the background to check for payment confirmation.
    """
    try:
        logger.info(f"Starting polling for md5_hash: {md5_hash} in chat {chat_id}")
        start_time = time.time()
        payment_confirmed = False
        polling_failed = False
        retries = 0

        while time.time() - start_time < 180: # Poll for 3 minutes
            await asyncio.sleep(10) # Wait for 10 seconds before checking

            try:
                if not khqr:
                    raise Exception("KHQR service not available.")

                loop = asyncio.get_running_loop()
                # Run the synchronous check_payment in a thread to avoid blocking
                payment_status = await loop.run_in_executor(
                    None, khqr.check_payment, md5_hash
                )
                logger.info(f"Polling for {md5_hash}: Status is '{payment_status}'")

                if payment_status == "PAID":
                    payment_confirmed = True
                    break # Exit the polling loop

            except Exception as e:
                logger.error(f"Error during payment poll for {md5_hash}: {e}")
                retries += 1
                if retries > 3:
                    logger.error(f"Stopping polling for {md5_hash} after multiple failures.")
                    polling_failed = True
                    break # Exit loop immediately after repeated failures

        # --- Handle Polling Result ---
        # First, delete the QR code message in all cases (success, failure, timeout)
        await context.bot.delete_message(chat_id=chat_id, message_id=qr_message_id)

        if polling_failed:
            await context.bot.send_message(
                chat_id=chat_id,
                text="Sorry, there was a problem verifying your payment status. Please try again later with /start."
            )
        elif payment_confirmed:
            confirmation_text = "✅ Payment confirmed!" # Fallback message
            try:
                # Get the actual transaction details
                payment_info = await asyncio.get_running_loop().run_in_executor(None, khqr.get_payment, md5_hash)
                logger.info(f"Received payment info for {md5_hash}: {payment_info}") # Added for debugging
                paid_amount = payment_info.get('amount')
                paid_currency = payment_info.get('currency')
                if paid_amount is not None and paid_currency is not None:
                    # The amount from the Bakong API is returned in the main currency unit (e.g., 0.03 for $0.03).
                    display_amount = float(paid_amount)

                    currency_symbol = "$" if paid_currency == "USD" else "៛"
                    confirmation_text = f"✅ Confirm payment: {currency_symbol}{display_amount:,.2f}"
            except Exception as get_payment_e:
                logger.error(f"Could not retrieve payment details for {md5_hash}: {get_payment_e}")

            await context.bot.send_message(chat_id=chat_id, text=confirmation_text)
            await context.bot.send_message(
                chat_id=chat_id,
                text="This transaction is complete. To make another payment, please use /start."
            )
            logger.info(f"Successfully processed payment for {md5_hash}.")
        else: # Timeout occurred
            logger.info(f"Payment for {md5_hash} timed out.")
            await context.bot.send_message(
                chat_id=chat_id,
                text="⚠️ Your payment request has expired. Please use /start to generate a new QR code."
            )

    except asyncio.CancelledError:
        logger.info(f"Polling task for {md5_hash} was cancelled.")
        # The cancel command handles message deletion and user notification.
    except Exception:
        error_traceback = traceback.format_exc()
        logger.error(f"An unexpected error occurred in polling task:\n{error_traceback}")
        try:
             # Try to inform the user about the failure
            await context.bot.send_message(chat_id=chat_id, text="An internal error occurred during payment verification.")
        except Exception as send_e:
            logger.error(f"Failed to send error message to user: {send_e}")
    finally:
        # Clean up the task from user_data, allowing new commands
        if context.user_data and 'payment_task' in context.user_data:
             del context.user_data['payment_task']
        if context.user_data and 'qr_message_id' in context.user_data:
             del context.user_data['qr_message_id']


# --- Bot Command Handlers ---

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Starts the conversation, preventing a new one if a payment is active."""
    # Check if a payment task is already running for this user.
    if context.user_data.get('payment_task'):
        await update.message.reply_text(
            "A payment request is already in progress. "
            "Please complete or cancel the current transaction using /cancel before starting a new one."
        )
        return ConversationHandler.END # Prevent starting a new conversation

    # If no task is active, proceed with starting a new transaction.
    keyboard = [
        [
            InlineKeyboardButton("USD ($)", callback_data="USD"),
            InlineKeyboardButton("KHR (៛)", callback_data="KHR"),
        ]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    await update.message.reply_text(
        "Welcome to the Bakong QR Bot!\n\nPlease choose a currency for the payment:",
        reply_markup=reply_markup,
    )
    return CHOOSING_CURRENCY


async def currency_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handles currency choice and asks if user wants to add an amount."""
    query = update.callback_query
    await query.answer()
    context.user_data["currency"] = query.data

    keyboard = [
        [
            InlineKeyboardButton("Add Specific Amount", callback_data="add_amount"),
        ],
        [
            InlineKeyboardButton("Skip (Payer enters amount)", callback_data="skip_amount"),
        ]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    await query.edit_message_text(
        text=f"You have selected {query.data}.\n\nDo you want to specify an amount for the QR code?",
        reply_markup=reply_markup
    )
    return CHOOSING_AMOUNT_OPTION


async def add_amount_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Asks the user to type the amount."""
    query = update.callback_query
    await query.answer()
    await query.edit_message_text(
        text=f"You have selected {context.user_data['currency']}. Please enter the amount to pay:"
    )
    return TYPING_AMOUNT


async def skip_amount_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handles skipping amount and calls the QR processing function."""
    query = update.callback_query
    await query.answer()
    status_message = await query.edit_message_text(text="Generating your KHQR code (without a specific amount), please wait...")
    return await process_qr_generation(update, context, amount=0.0, status_message_id=status_message.message_id)


async def amount_received(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Receives amount text, parses it, and calls the QR processing function."""
    amount_text = update.message.text
    try:
        amount = float(amount_text)
        if amount <= 0:
            await update.message.reply_text("Please enter a positive amount.")
            return TYPING_AMOUNT
    except ValueError:
        await update.message.reply_text("That doesn't look like a valid number. Please try again.")
        return TYPING_AMOUNT

    status_message = await update.message.reply_text("Generating your KHQR code, please wait...")
    # Pass the status message ID to be deleted after generation
    return await process_qr_generation(
        update,
        context,
        amount,
        status_message_id=status_message.message_id
    )


async def process_qr_generation(update: Update, context: ContextTypes.DEFAULT_TYPE, amount: float, status_message_id: int) -> int:
    """The core logic to generate QR, send it, and start the polling task."""
    currency = context.user_data.get("currency")
    chat_id = update.effective_chat.id

    try:
        qr_image_bytes, error_details, md5_hash = await generate_khqr_code(currency, amount)

        # If generation fails, edit the status message with the error and end.
        if not (qr_image_bytes and md5_hash):
             default_error = "Please check your Bakong API token and merchant details."
             full_error_message = f"Sorry, I couldn't generate the QR code.\n\nReason: {error_details or default_error}"
             await context.bot.edit_message_text(text=full_error_message, chat_id=chat_id, message_id=status_message_id)
             return ConversationHandler.END

        # If successful, delete the "Generating..." status message.
        await context.bot.delete_message(chat_id=chat_id, message_id=status_message_id)

        # Then send the new photo message.
        caption = "Please scan this QR code to pay. This request will expire in 3 minutes."
        if amount == 0.0:
            caption = "Please scan this QR code and enter the amount to pay. This request will expire in 3 minutes."

        sent_message = await context.bot.send_photo(
            chat_id=chat_id,
            photo=qr_image_bytes,
            caption=caption
        )

        # Start the background polling task
        task = asyncio.create_task(
            poll_for_payment(
                context,
                chat_id,
                sent_message.message_id,
                md5_hash,
            )
        )
        # Store the task and message ID so we can cancel it later
        context.user_data['payment_task'] = task
        context.user_data['qr_message_id'] = sent_message.message_id

    except Exception:
        error_traceback = traceback.format_exc()
        logger.error(f"An unexpected error occurred in process_qr_generation:\n{error_traceback}")
        # On unexpected error, also try to edit the status message.
        try:
            await context.bot.edit_message_text(
                text="An unexpected error occurred. Please contact the administrator.",
                chat_id=chat_id,
                message_id=status_message_id
            )
        except Exception as edit_e:
            logger.error(f"Could not edit status message on error: {edit_e}")
            # Fallback to sending a new message if edit fails
            await context.bot.send_message(chat_id=chat_id, text="An unexpected error occurred. Please contact the administrator.")

    finally:
        return ConversationHandler.END


async def generate_khqr_code(currency: str, amount: float) -> tuple[bytes | None, str | None, str | None]:
    """Uses the library to generate QR string, MD5 hash, and image bytes."""
    if not khqr:
        return None, "KHQR Service is not initialized.", None
    if MERCHANT_DETAILS["merchant_name"] == "Your Merchant Name" or MERCHANT_DETAILS["bank_account"] == "user_name@bank":
        error_msg = "Configuration Error: Default merchant details have not been updated."
        logger.error(error_msg)
        return None, error_msg, None
    try:
        payload = {
            **MERCHANT_DETAILS,
            "amount": amount,
            "currency": currency,
            "bill_number": f"TXN-{int(time.time())}",
            "static": False
        }
        qr_string = khqr.create_qr(**payload)
        md5_hash = khqr.generate_md5(qr_string)
        image_bytes = khqr.qr_image(qr_string, format='bytes')
        return image_bytes, None, md5_hash
    except Exception as e:
        logger.error(f"An unexpected error in generate_khqr_code: {e}")
        return None, str(e), None


async def cancel_active_task(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Helper function to cancel a running payment task."""
    task = context.user_data.get('payment_task')
    qr_message_id = context.user_data.get('qr_message_id')
    chat_id = update.effective_chat.id

    if task and not task.done():
        task.cancel()
        logger.info(f"Cancelled task for chat {chat_id}")
        if qr_message_id:
            try:
                await context.bot.delete_message(chat_id=chat_id, message_id=qr_message_id)
            except Exception as e:
                logger.warning(f"Failed to delete message on cancel: {e}")

    # Clean up user_data
    if context.user_data and 'payment_task' in context.user_data:
        del context.user_data['payment_task']
    if context.user_data and 'qr_message_id' in context.user_data:
        del context.user_data['qr_message_id']


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles the /cancel command, stopping any active payment check."""
    if context.user_data.get('payment_task'):
        await cancel_active_task(update, context)
        await update.message.reply_text(
            "The current payment request has been cancelled. You can start a new one with /start."
        )
    else:
        await update.message.reply_text(
            "There is no active payment request to cancel. You can start one with /start."
        )

async def conversation_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Cancels the initial conversation part (currency/amount)."""
    await update.message.reply_text("Operation cancelled. Use /start to begin again.")
    context.user_data.clear()
    return ConversationHandler.END


def main() -> None:
    """Run the bot."""
    if not khqr:
        print("KHQR library failed to initialize. Bot cannot generate QR codes.")

    application = (
        Application.builder()
        .token(TELEGRAM_BOT_TOKEN)
        .build()
    )

    conv_handler = ConversationHandler(
        entry_points=[CommandHandler("start", start)],
        states={
            CHOOSING_CURRENCY: [CallbackQueryHandler(currency_choice, pattern="^(USD|KHR)$")],
            CHOOSING_AMOUNT_OPTION: [
                CallbackQueryHandler(add_amount_choice, pattern="^add_amount$"),
                CallbackQueryHandler(skip_amount_choice, pattern="^skip_amount$"),
            ],
            TYPING_AMOUNT: [MessageHandler(filters.TEXT & ~filters.COMMAND, amount_received)],
        },
        fallbacks=[CommandHandler("cancel", conversation_cancel)],
    )

    application.add_handler(conv_handler)
    # The main cancel handler for when the conversation is over but a task is running
    application.add_handler(CommandHandler("cancel", cancel_command))
    
    print("Bot is running...")
    application.run_polling()


if __name__ == "__main__":
    main()

