#!/usr/bin/env python3
"""
Simple IMAP server to serve mbox files for testing gmail_orders_scan.py
Based on Python's imaplib and email libraries
"""

import asyncio
import email
import mailbox
import socket
import threading
import time
from datetime import datetime
from email.utils import parsedate_to_datetime


class SimpleIMAPServer:
    def __init__(self, mbox_path, host='localhost', port=1143):
        self.mbox_path = mbox_path
        self.host = host
        self.port = port
        self.mbox = None
        self.messages = []
        
    def load_mbox(self):
        """Load messages from mbox file"""
        print(f"Loading mbox: {self.mbox_path}")
        try:
            self.mbox = mailbox.mbox(self.mbox_path)
            self.messages = list(self.mbox)
            print(f"Loaded {len(self.messages)} messages")
        except Exception as e:
            print(f"Error loading mbox: {e}")
            return False
        return True
    
    def handle_client(self, client_socket, address):
        """Handle IMAP client connection"""
        print(f"Client connected from {address}")
        
        try:
            # Send greeting
            client_socket.send(b"* OK Simple IMAP Server ready\\r\\n")
            
            authenticated = False
            selected = False
            
            while True:
                try:
                    data = client_socket.recv(1024).decode('utf-8').strip()
                    if not data:
                        break
                    
                    print(f"Received: {data}")
                    parts = data.split(' ', 2)
                    tag = parts[0]
                    command = parts[1].upper() if len(parts) > 1 else ""
                    args = parts[2] if len(parts) > 2 else ""
                    
                    if command == "LOGIN":
                        # Simple login - accept any credentials
                        authenticated = True
                        response = f"{tag} OK LOGIN completed\\r\\n"
                        
                    elif command == "LIST":
                        # List mailboxes
                        response = f'* LIST () "/" "INBOX"\\r\\n{tag} OK LIST completed\\r\\n'
                        
                    elif command == "SELECT":
                        if authenticated:
                            selected = True
                            response = f"* {len(self.messages)} EXISTS\\r\\n* {len(self.messages)} RECENT\\r\\n* FLAGS (\\\\Seen \\\\Answered \\\\Flagged \\\\Deleted \\\\Draft)\\r\\n* OK [PERMANENTFLAGS (\\\\Seen \\\\Answered \\\\Flagged \\\\Deleted \\\\Draft \\\\*)] Flags permitted.\\r\\n{tag} OK [READ-WRITE] SELECT completed\\r\\n"
                        else:
                            response = f"{tag} NO Please authenticate first\\r\\n"
                            
                    elif command == "SEARCH":
                        if selected:
                            # Return all message numbers
                            msg_nums = " ".join(str(i+1) for i in range(len(self.messages)))
                            response = f"* SEARCH {msg_nums}\\r\\n{tag} OK SEARCH completed\\r\\n"
                        else:
                            response = f"{tag} NO Please select mailbox first\\r\\n"
                            
                    elif command == "FETCH":
                        if selected:
                            response = self.handle_fetch(tag, args)
                        else:
                            response = f"{tag} NO Please select mailbox first\\r\\n"
                            
                    elif command == "LOGOUT":
                        response = f"* BYE IMAP4rev1 Server logging out\\r\\n{tag} OK LOGOUT completed\\r\\n"
                        client_socket.send(response.encode('utf-8'))
                        break
                        
                    else:
                        response = f"{tag} BAD Command not recognized\\r\\n"
                    
                    client_socket.send(response.encode('utf-8'))
                    
                except Exception as e:
                    print(f"Error handling command: {e}")
                    break
                    
        except Exception as e:
            print(f"Error handling client: {e}")
        finally:
            client_socket.close()
            print(f"Client {address} disconnected")
    
    def handle_fetch(self, tag, args):
        """Handle FETCH command"""
        try:
            # Parse FETCH arguments - simple implementation
            if "RFC822" in args.upper():
                # Return full message
                parts = args.split()
                msg_num = int(parts[0])
                
                if 1 <= msg_num <= len(self.messages):
                    msg = self.messages[msg_num - 1]
                    msg_bytes = bytes(msg)
                    msg_str = msg_bytes.decode('utf-8', errors='replace')
                    # Escape and prepare for IMAP response
                    msg_str = msg_str.replace('\\r\\n', '\\n').replace('\\n', '\\r\\n')
                    size = len(msg_str.encode('utf-8'))
                    
                    response = f"* {msg_num} FETCH (RFC822 {{{size}}}\\r\\n{msg_str})\\r\\n{tag} OK FETCH completed\\r\\n"
                else:
                    response = f"{tag} NO Invalid message number\\r\\n"
            else:
                # Basic FETCH implementation
                response = f"{tag} OK FETCH completed\\r\\n"
                
            return response
            
        except Exception as e:
            print(f"Error in FETCH: {e}")
            return f"{tag} NO FETCH failed\\r\\n"
    
    def start(self):
        """Start the IMAP server"""
        if not self.load_mbox():
            return False
            
        server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        
        try:
            server_socket.bind((self.host, self.port))
            server_socket.listen(5)
            print(f"IMAP server started on {self.host}:{self.port}")
            print(f"Serving {len(self.messages)} messages from {self.mbox_path}")
            
            while True:
                client_socket, address = server_socket.accept()
                client_thread = threading.Thread(
                    target=self.handle_client,
                    args=(client_socket, address)
                )
                client_thread.daemon = True
                client_thread.start()
                
        except KeyboardInterrupt:
            print("\\nShutting down server...")
        except Exception as e:
            print(f"Server error: {e}")
        finally:
            server_socket.close()


if __name__ == "__main__":
    import sys
    
    if len(sys.argv) != 2:
        print("Usage: python simple_imap_server.py <mbox_file>")
        sys.exit(1)
    
    mbox_path = sys.argv[1]
    server = SimpleIMAPServer(mbox_path)
    server.start()